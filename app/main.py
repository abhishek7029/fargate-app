"""FastAPI app: ECS Fargate discovery, logs, task inspect, and browser shell via ECS Exec."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote

import boto3
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.auth import SESSION_SECRET, session_user, verify_credentials
from app.ecs_client import EcsClient
from app.shell_session import run_exec_bridge

STATIC_DIR = Path(__file__).resolve().parent / "static"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

app = FastAPI(title="ECS Exec Shell UI", version="1.0.0")
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    max_age=60 * 60 * 24 * 7,
    same_site="lax",
    https_only=False,
)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

_region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
_ecs: EcsClient | None = None
_ecs_init_error: str | None = None


def get_ecs() -> EcsClient:
    global _ecs, _ecs_init_error
    if _ecs is None:
        try:
            _ecs = EcsClient(region=_region)
            _ecs_init_error = None
        except Exception as e:
            _ecs_init_error = str(e)
            raise HTTPException(
                status_code=503,
                detail=f"AWS client init failed: {e}",
            )
    return _ecs


def _session_user_ws(ws: WebSocket) -> str | None:
    raw = ws.scope.get("session") or {}
    u = raw.get("user")
    return u if isinstance(u, str) and u else None


def require_user(request: Request) -> str:
    u = session_user(request)
    if not u:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return u


AuthUser = Annotated[str, Depends(require_user)]


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Unauthenticated liveness for load balancers."""
    return {"status": "ok"}


@app.get("/login")
def login_get(request: Request, error: int | None = None):
    if session_user(request):
        return RedirectResponse(url="/", status_code=302)
    err_msg = "Invalid username or password." if error == 1 else None
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "error": err_msg},
    )


@app.post("/login")
def login_post(request: Request, username: str = Form(), password: str = Form()):
    if verify_credentials(username.strip(), password):
        request.session["user"] = username.strip()
        return RedirectResponse(url="/", status_code=302)
    return RedirectResponse(url="/login?error=1", status_code=302)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)


@app.get("/")
def index(request: Request):
    if not session_user(request):
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse(TEMPLATES_DIR / "index.html")


def _resolve_cluster_arn(cluster: str) -> str:
    c = unquote(cluster)
    if c.startswith("arn:aws:ecs:"):
        return c
    for item in get_ecs().list_clusters():
        if item["name"] == c or item["arn"] == c or item["arn"].endswith(f"/{c}"):
            return item["arn"]
    raise HTTPException(status_code=404, detail=f"Cluster not found: {c}")


def _resolve_task_id(task: str) -> str:
    """
    Return a value ECS will accept in the tasks[] list of DescribeTasks.
    If it's already a full ARN pass it through; otherwise return the short
    task ID — ECS resolves short IDs when cluster is also specified.
    Never construct a fake ARN by prepending the cluster ARN; that produces
    an ARN with resource type 'cluster', which ECS rejects with
    InvalidParameterException: Unsupported resource type: cluster.
    """
    t = unquote(task)
    return t  # full ARN or short UUID — both accepted by DescribeTasks


@app.get("/api/health")
def health(_user: AuthUser) -> dict[str, object]:
    out: dict[str, object] = {"status": "ok"}
    try:
        ident = boto3.client("sts", region_name=_region).get_caller_identity()
        out["aws_identity"] = {
            "Arn": ident.get("Arn"),
            "Account": ident.get("Account"),
            "UserId": ident.get("UserId"),
        }
    except ClientError as e:
        out["aws_identity_error"] = str(e)
    return out


@app.get("/api/debug")
def api_debug(_user: AuthUser) -> dict[str, object]:
    """Diagnostic endpoint — shows resolved region, identity, and any init error."""
    import boto3.session as _bs

    sess = _bs.Session()
    info: dict[str, object] = {
        "env_AWS_REGION": os.environ.get("AWS_REGION"),
        "env_AWS_DEFAULT_REGION": os.environ.get("AWS_DEFAULT_REGION"),
        "boto3_session_region": sess.region_name,
        "ecs_client_init_error": _ecs_init_error,
    }
    try:
        sts = boto3.client("sts", region_name=sess.region_name or _region)
        identity = sts.get_caller_identity()
        info["caller_identity"] = {
            "Arn": identity.get("Arn"),
            "Account": identity.get("Account"),
            "UserId": identity.get("UserId"),
        }
    except Exception as e:
        info["caller_identity_error"] = str(e)
    return info


@app.get("/api/clusters")
def api_clusters(_user: AuthUser) -> list[dict[str, str]]:
    return get_ecs().list_clusters()


@app.get("/api/clusters/{cluster}/services")
def api_services(cluster: str, _user: AuthUser) -> list[dict[str, str]]:
    arn = _resolve_cluster_arn(cluster)
    return get_ecs().list_services(arn)


@app.get("/api/clusters/{cluster}/tasks")
def api_tasks(
    cluster: str,
    _user: AuthUser,
    service: str | None = Query(None, description="Optional ECS service name filter"),
) -> JSONResponse:
    arn = _resolve_cluster_arn(cluster)
    task_arns = get_ecs().list_tasks(arn, service_name=service)
    tasks = get_ecs().describe_tasks(arn, task_arns)
    slim: list[dict[str, object]] = []
    for task in tasks:
        containers = []
        for c in task.get("containers", []) or []:
            containers.append(
                {
                    "name": c.get("name"),
                    "lastStatus": c.get("lastStatus"),
                    "healthStatus": c.get("healthStatus"),
                    "runtimeId": c.get("runtimeId"),
                    "logStreamName": c.get("logStreamName"),
                }
            )
        group = (task.get("group") or "")
        slim.append(
            {
                "taskArn": task.get("taskArn"),
                "taskId": (task.get("taskArn") or "").split("/")[-1],
                "lastStatus": task.get("lastStatus"),
                "desiredStatus": task.get("desiredStatus"),
                "startedAt": str(task.get("startedAt")) if task.get("startedAt") else None,
                "group": group,
                "availabilityZone": task.get("availabilityZone"),
                "taskDefinitionArn": task.get("taskDefinitionArn"),
                "containers": containers,
            }
        )
    return JSONResponse(slim)


@app.get("/api/clusters/{cluster}/tasks/{task}/inspect")
def api_inspect(cluster: str, task: str, _user: AuthUser) -> dict[str, object]:
    arn = _resolve_cluster_arn(cluster)
    task_ref = _resolve_task_id(task)
    desc = get_ecs().describe_tasks(arn, [task_ref])
    if not desc:
        raise HTTPException(status_code=404, detail="Task not found")
    t = desc[0]
    td_arn = t.get("taskDefinitionArn")
    if not td_arn:
        raise HTTPException(status_code=500, detail="Task has no taskDefinitionArn")
    td = get_ecs().describe_task_definition(td_arn)
    return {"task": t, "taskDefinition": td}


@app.get("/api/clusters/{cluster}/tasks/{task}/logs")
def api_logs(
    cluster: str,
    task: str,
    _user: AuthUser,
    container: str = Query(..., description="Container name"),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, object]:
    arn = _resolve_cluster_arn(cluster)
    task_ref = _resolve_task_id(task)
    desc = get_ecs().describe_tasks(arn, [task_ref])
    if not desc:
        raise HTTPException(status_code=404, detail="Task not found")
    t = desc[0]

    # Short task ID used for constructing the stream name when ECS omits logStreamName
    task_id = (t.get("taskArn") or task_ref).split("/")[-1]

    # logStreamName is populated by ECS only after the container has started writing.
    # Fall back to constructing it from the task definition's awslogs options.
    log_stream: str | None = None
    for c in t.get("containers", []) or []:
        if c.get("name") == container:
            log_stream = c.get("logStreamName") or None
            break

    td_arn = t.get("taskDefinitionArn")
    if not td_arn:
        raise HTTPException(status_code=500, detail="Missing task definition ARN")
    td = get_ecs().describe_task_definition(td_arn)

    log_group: str | None = None
    awslogs_prefix: str | None = None
    for cd in td.get("containerDefinitions", []) or []:
        if cd.get("name") != container:
            continue
        lc = cd.get("logConfiguration") or {}
        if lc.get("logDriver") == "awslogs":
            opts = lc.get("options") or {}
            log_group = opts.get("awslogs-group")
            awslogs_prefix = opts.get("awslogs-stream-prefix")
        break

    if not log_group:
        raise HTTPException(
            status_code=400,
            detail="Container is not using the awslogs log driver in its task definition.",
        )

    # Construct stream name when ECS did not supply it.
    # Standard awslogs format: {prefix}/{container-name}/{task-id}
    if not log_stream:
        if awslogs_prefix:
            log_stream = f"{awslogs_prefix}/{container}/{task_id}"
        else:
            # No prefix configured — ECS uses the bare task ID as the stream name
            log_stream = task_id

    lines, err = get_ecs().tail_logs(log_group, log_stream, limit=limit)
    return {
        "logGroup": log_group,
        "logStream": log_stream,
        "events": lines,
        "error": err,
    }


@app.get("/api/shell-preflight")
def api_shell_preflight(_user: AuthUser) -> dict[str, object]:
    """Check whether aws CLI and session-manager-plugin are available in PATH."""
    import shutil
    result: dict[str, object] = {}
    result["aws_cli"] = bool(shutil.which("aws"))
    result["session_manager_plugin"] = bool(shutil.which("session-manager-plugin"))
    result["ready"] = result["aws_cli"] and result["session_manager_plugin"]
    if not result["ready"]:
        missing = [k for k, v in result.items() if k != "ready" and not v]
        result["hint"] = f"Missing from PATH: {', '.join(missing)}. See README."
    return result


@app.websocket("/ws/shell")
async def ws_shell(ws: WebSocket) -> None:
    await ws.accept()
    if not _session_user_ws(ws):
        await ws.send_text(json.dumps({"type": "error", "message": "Not authenticated"}))
        await ws.close(code=4401)
        return

    cluster = ws.query_params.get("cluster")
    task = ws.query_params.get("task")
    container = ws.query_params.get("container")
    shell = ws.query_params.get("shell") or "/bin/sh"
    rows = int(ws.query_params.get("rows") or "24")
    cols = int(ws.query_params.get("cols") or "80")

    if not cluster or not task or not container:
        await ws.close(code=4400, reason="cluster, task, and container are required")
        return

    try:
        cluster_arn = _resolve_cluster_arn(cluster)
        task_arn = _resolve_task_id(task)
    except HTTPException as e:
        await ws.send_text(json.dumps({"type": "error", "message": e.detail}))
        await ws.close()
        return

    stdin_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    bridge: asyncio.Task[None] | None = None

    async def on_stdout(data: bytes) -> None:
        if not data:
            await ws.send_text(json.dumps({"type": "exit"}))
            return
        await ws.send_bytes(data)

    def on_exit(_code: int | None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _stop() -> None:
            try:
                stdin_queue.put_nowait(None)
            except Exception:
                pass

        loop.call_soon(_stop)

    try:
        await ws.send_text(json.dumps({"type": "ready"}))
        # Show a visible banner in the terminal before the AWS CLI output arrives
        banner = (
            f"\x1b[33m⟳ Opening ECS Exec session...\x1b[0m\r\n"
            f"  cluster  : {cluster_arn.split('/')[-1]}\r\n"
            f"  task     : {task_arn}\r\n"
            f"  container: {container}\r\n"
            f"  command  : {shell}\r\n\r\n"
        ).encode()
        await ws.send_bytes(banner)

        bridge = asyncio.create_task(
            run_exec_bridge(
                cluster=cluster_arn,
                task_arn=task_arn,
                container=container,
                shell_command=shell,
                on_stdout=on_stdout,
                on_exit=on_exit,
                stdin_queue=stdin_queue,
                initial_rows=rows,
                initial_cols=cols,
            )
        )

        while True:
            try:
                msg = await ws.receive()
            except WebSocketDisconnect:
                await stdin_queue.put(None)
                break
            if msg.get("type") == "websocket.disconnect":
                await stdin_queue.put(None)
                break
            if "bytes" in msg and msg["bytes"] is not None:
                await stdin_queue.put(msg["bytes"])
            elif "text" in msg and msg["text"] is not None:
                text = msg["text"]
                if text.startswith('{"type":"resize"'):
                    try:
                        o = json.loads(text)
                        if o.get("type") == "resize":
                            r, c = int(o.get("rows", rows)), int(o.get("cols", cols))
                            await stdin_queue.put(
                                f"\x1b[[WINSIZE:{r};{c}".encode("utf-8")
                            )
                    except (json.JSONDecodeError, ValueError):
                        pass
                else:
                    await stdin_queue.put(msg["text"].encode("utf-8"))
    finally:
        await stdin_queue.put(None)
        if bridge is not None:
            try:
                await asyncio.wait_for(bridge, timeout=15)
            except asyncio.TimeoutError:
                bridge.cancel()


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
