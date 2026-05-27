# ECS Exec Shell UI

Python web app to browse **Amazon ECS** clusters (including **Fargate**), inspect tasks and task definitions, tail **CloudWatch Logs** (when using the `awslogs` driver), and open an **interactive shell** in a container through **ECS Exec** — using the **IAM credentials of where the app runs** (for example an **EC2 instance profile** or the task role of the app itself).

## What you get

- Web UI listing **clusters**, optional **service** filter, **running tasks**, and **containers**
- **Shell** tab: browser terminal ([xterm.js](https://xtermjs.org/)) bridged to `aws ecs execute-command` on the server
- **Task & task def** tab: JSON from `DescribeTasks` + sanitized `DescribeTaskDefinition` (environment values matching obvious secret-like keys are redacted)
- **Logs** tab: recent log lines via `GetLogEvents` when the task uses **awslogs** and the task reports a `logStreamName`
- **Login** page (session cookie) before the main UI; **`GET /healthz`** for load-balancer probes (no auth)

## Requirements on the ECS side (for Exec)

Your **target** Fargate/ECS tasks must be configured for ECS Exec (AWS docs: *Using ECS Exec for access*). In practice that usually means:

- Cluster / service / task definition support for execute command (e.g. `enableExecuteCommand` where applicable)
- Task IAM permissions for SSM messaging used by Exec
- Platform: Fargate **1.4.0+** (or EC2 with supported agent)
- **AWS CLI v2** and **Session Manager plugin** on the **machine running this app** (included in the provided `Dockerfile`)

If Exec is not enabled, listing and logs may still work; the shell will fail with an error from the AWS CLI.

## IAM permissions (host role)

Grant the role attached to the host (EC2 instance profile, ECS task role for this app, etc.) at least:

- `ecs:ListClusters`, `ecs:DescribeClusters` (optional if you only list)
- `ecs:ListServices`, `ecs:ListTasks`, `ecs:DescribeTasks`
- `ecs:DescribeTaskDefinition`
- `ecs:ExecuteCommand`
- `ssmmessages:CreateControlChannel`, `ssmmessages:CreateDataChannel`, `ssmmessages:OpenControlChannel`, `ssmmessages:OpenDataChannel`
- Logs (for the Logs tab): `logs:GetLogEvents` on the relevant log groups (often `logs:DescribeLogStreams` is not strictly required for `GetLogEvents` if you already know the stream name from ECS)

Tighten resources (`Resource`) to specific clusters/log groups for production.

## Login (browser session)

- **`GET /login`** — sign-in page (ninja-themed background).
- **`POST /login`** — form fields `username` and `password`.
- **`POST /logout`** — clears session (button on main UI).

Unauthenticated **`GET /healthz`** returns `{"status":"ok"}` for load balancers.

**Important:** Do not rely on default credentials in production. Set `AUTH_USERNAME`, `AUTH_PASSWORD`, and a long random `SESSION_SECRET` via environment or secrets manager. Anyone who can log in can use the app’s AWS permissions.

## Run locally (development)

```bash
cd /path/to/this/repo
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export AWS_REGION=us-east-1   # or your region
uvicorn app.main:app --reload --host 127.0.0.1 --port 8080
```

Open `http://127.0.0.1:8080`. Your local AWS credentials (`aws configure`, SSO, env vars) are used.

You still need **AWS CLI v2** and **session-manager-plugin** installed on your laptop for the shell to work locally.

## Run with Docker

```bash
cd /path/to/this/repo
docker build -t ecs-exec-ui .
docker run --rm -p 8080:8080 \
  -e AWS_REGION=us-east-1 \
  -v ~/.aws:/root/.aws:ro \
  ecs-exec-ui
```

On **EC2**, prefer **no** `~/.aws` volume: mount the instance metadata credentials by leaving default credential chain, and set `AWS_REGION`.

Example on EC2:

```bash
docker run --rm -p 8080:8080 -e AWS_REGION=us-east-1 ecs-exec-ui
```

Put the instance in a **security group** that only allows your IP or VPN to **8080**, or place an **ALB** in front. **Change default login credentials** and set **`SESSION_SECRET`** for production.

## Configuration

| Variable | Meaning |
|----------|---------|
| `AWS_REGION` / `AWS_DEFAULT_REGION` | Region for ECS, STS, and Logs clients |
| `AUTH_USERNAME` | Login username (default `admin`; set in production) |
| `AUTH_PASSWORD` | Login password (default `shaktimaan`; set in production) |
| `SESSION_SECRET` | Secret for signing session cookies (recommended: long random string) |

## API (short)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/healthz` | Liveness (no auth) |
| GET | `/login` | Login page |
| POST | `/login` | Form login |
| POST | `/logout` | End session |
| GET | `/api/health` | AWS identity (requires login) |
| GET | `/api/clusters` | List cluster ARNs (as names in UI) |
| GET | `/api/clusters/{cluster}/services` | List services |
| GET | `/api/clusters/{cluster}/tasks?service=` | Running tasks + containers |
| GET | `/api/clusters/{cluster}/tasks/{taskId}/inspect` | Describe task + task definition JSON |
| GET | `/api/clusters/{cluster}/tasks/{taskId}/logs?container=` | Tail recent logs |
| WS | `/ws/shell?cluster=&task=&container=&shell=` | Interactive shell |

`cluster` can be the short cluster name or full cluster ARN. `task` can be short task ID or full task ARN.

## Security notes

- Anyone who can **log in** can use the app’s **AWS permissions** (ECS Exec, logs, etc.). Use strong unique credentials and network controls.
- Default **login credentials** are for demos only; **rotate** them and set a random **`SESSION_SECRET`** for real deployments.
- Task definition JSON may still contain sensitive data; only a subset of env values are redacted.
- Prefer **private subnets**, **Security Groups**, and (optionally) an additional reverse proxy in front.

## License

Use and modify freely for internal tooling.
