"""ECS discovery, logs, and task definition helpers using boto3 default credentials."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import boto3
import boto3.session
from botocore.exceptions import ClientError, NoRegionError

# Hide obvious secret-like env values in API responses
_SECRET_KEY_RE = re.compile(
    r"(secret|password|token|api_?key|auth|credential|private)",
    re.IGNORECASE,
)


def _redact_env_value(key: str, value: str) -> str:
    if _SECRET_KEY_RE.search(key):
        return "***"
    return value


def _resolve_region(region: str | None) -> str | None:
    """
    Return the effective region: env/arg first, then IMDS/config auto-detection.
    Returns None only if truly undiscoverable (caller should raise a clear error).
    """
    if region:
        return region
    # boto3 session can pick up region from ~/.aws/config, IMDS (EC2), ECS task metadata, etc.
    sess = boto3.session.Session()
    discovered = sess.region_name
    return discovered or None


@dataclass
class EcsClient:
    region: str | None = None

    def __post_init__(self) -> None:
        effective = _resolve_region(self.region)
        kwargs: dict[str, Any] = {}
        if effective:
            kwargs["region_name"] = effective
        try:
            self._ecs = boto3.client("ecs", **kwargs)
            self._logs = boto3.client("logs", **kwargs)
        except NoRegionError:
            raise RuntimeError(
                "AWS region is not configured. Set the AWS_REGION environment variable "
                "or attach an IAM instance/task role that includes region information."
            )

    def list_clusters(self) -> list[dict[str, str]]:
        names: list[str] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"maxResults": 100}
            if token:
                params["nextToken"] = token
            resp = self._ecs.list_clusters(**params)
            arns = resp.get("clusterArns", [])
            names.extend(arns)
            token = resp.get("nextToken")
            if not token:
                break
        names.sort()
        return [{"arn": arn, "name": arn.split("/")[-1]} for arn in names]

    def list_tasks(self, cluster_arn: str, service_name: str | None = None) -> list[str]:
        task_arns: list[str] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "cluster": cluster_arn,
                "desiredStatus": "RUNNING",
                "maxResults": 100,
            }
            if service_name:
                params["serviceName"] = service_name
            if token:
                params["nextToken"] = token
            resp = self._ecs.list_tasks(**params)
            task_arns.extend(resp.get("taskArns", []))
            token = resp.get("nextToken")
            if not token:
                break
        return task_arns

    def list_services(self, cluster_arn: str) -> list[dict[str, str]]:
        arns: list[str] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"cluster": cluster_arn, "maxResults": 100}
            if token:
                params["nextToken"] = token
            resp = self._ecs.list_services(**params)
            arns.extend(resp.get("serviceArns", []))
            token = resp.get("nextToken")
            if not token:
                break
        arns.sort()
        return [{"arn": a, "name": a.split("/")[-1]} for a in arns]

    def describe_tasks(self, cluster_arn: str, task_arns: list[str]) -> list[dict[str, Any]]:
        if not task_arns:
            return []
        out: list[dict[str, Any]] = []
        # describe_tasks accepts up to 100 at a time
        for i in range(0, len(task_arns), 100):
            chunk = task_arns[i : i + 100]
            resp = self._ecs.describe_tasks(cluster=cluster_arn, tasks=chunk)
            out.extend(resp.get("tasks", []))
        return out

    def describe_task_definition(self, task_def_arn: str) -> dict[str, Any]:
        resp = self._ecs.describe_task_definition(
            taskDefinition=task_def_arn, include=["TAGS"]
        )
        d = resp.get("taskDefinition") or {}
        td: dict[str, Any] = {
            "family": d.get("family"),
            "revision": d.get("revision"),
            "taskRoleArn": d.get("taskRoleArn"),
            "executionRoleArn": d.get("executionRoleArn"),
            "networkMode": d.get("networkMode"),
            "cpu": d.get("cpu"),
            "memory": d.get("memory"),
            "requiresCompatibilities": d.get("requiresCompatibilities", []),
            "containerDefinitions": [],
        }
        for c in d.get("containerDefinitions", []) or []:
            env_list = []
            for e in c.get("environment", []) or []:
                k, v = e.get("name", ""), e.get("value", "")
                env_list.append({"name": k, "value": _redact_env_value(k, v)})
            td["containerDefinitions"].append(
                {
                    "name": c.get("name"),
                    "image": c.get("image"),
                    "essential": c.get("essential"),
                    "command": c.get("command"),
                    "entryPoint": c.get("entryPoint"),
                    "cpu": c.get("cpu"),
                    "memory": c.get("memory"),
                    "environment": env_list,
                    "logConfiguration": c.get("logConfiguration"),
                    "mountPoints": c.get("mountPoints", []),
                    "portMappings": c.get("portMappings", []),
                    "healthCheck": c.get("healthCheck"),
                }
            )
        return td

    def tail_logs(
        self,
        log_group: str,
        log_stream: str,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return recent log events (newest last) and optional error message."""
        try:
            resp = self._logs.get_log_events(
                logGroupName=log_group,
                logStreamName=log_stream,
                limit=limit,
                startFromHead=False,
            )
            events = resp.get("events", [])
            lines = [
                {"timestamp": e.get("timestamp"), "message": e.get("message", "")}
                for e in events
            ]
            return lines, None
        except ClientError as e:
            return [], str(e)
