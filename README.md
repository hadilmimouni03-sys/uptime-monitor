# Uptime Monitor API

A small REST API that keeps a list of websites and checks whether they are up. Each check records the HTTP status and the response time, and the results are exposed as Prometheus metrics so they can be graphed in Grafana.

Built with FastAPI. The repo also contains the Docker setup, Kubernetes manifests, the CI/CD pipeline and the monitoring stack.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Liveness check |
| POST | `/monitors` | Add a URL to monitor |
| GET | `/monitors` | List monitors with their last check |
| GET | `/monitors/{id}` | Monitor details and the last 20 checks |
| DELETE | `/monitors/{id}` | Remove a monitor |
| POST | `/monitors/{id}/check` | Run a check now |
| GET | `/metrics` | Prometheus metrics |
| GET | `/docs` | Swagger UI |

Only public hosts are accepted. URLs that resolve to private, loopback, link-local or any other non-global address (`localhost`, `10.x`, `169.254.169.254`, `::ffff:127.0.0.1`...) are rejected to prevent SSRF, and redirects are not followed.

To protect against DNS rebinding, each check resolves the host once, validates every returned address, and then connects to that exact IP. The original hostname is still sent in the `Host` header and used for TLS (SNI and certificate verification), so HTTPS works normally.

## Project structure

```
app/
  main.py            API routes and check logic
  safe_http.py       DNS validation and IP-pinned HTTP client
  observability.py   JSON logging, metrics, tracing
tests/               pytest suite (outbound HTTP is mocked with respx)
k8s/                 Kubernetes manifests (kustomize)
monitoring/          Prometheus config and Grafana dashboard
.github/workflows/   CI/CD pipeline
.zap/                ZAP scan rules
Dockerfile
docker-compose.yml
kind-config.yaml
```

## Running locally

Requires Python 3.12.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

The API is on http://localhost:8000 and the docs on http://localhost:8000/docs.

Tests and linting:

```bash
pytest --cov=app
ruff check . && ruff format --check .
bandit -r app
```

## Docker

Build and run the API alone:

```bash
docker build -t uptime-monitor .
docker run -p 8000:8000 uptime-monitor
```

Or pull the published image:

```bash
docker pull hadil003/uptime-monitor:latest
```

### Full stack with Docker Compose

```bash
docker compose up -d --build
```

| Service | URL |
|---------|-----|
| API | http://localhost:8000 |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 (dashboard "Uptime Monitor") |
| Jaeger | http://localhost:16686 |

Stop it with `docker compose down`.

## API examples

```bash
curl -X POST http://localhost:8000/monitors \
  -H "Content-Type: application/json" \
  -d '{"name": "GitHub", "url": "https://github.com"}'
```
```json
{"id": 1, "name": "GitHub", "url": "https://github.com/", "created_at": "2026-12-19T20:45:21.419319+00:00", "last_check": null}
```

```bash
curl -X POST http://localhost:8000/monitors/1/check
```
```json
{"monitor_id": 1, "checked_at": "2026-12-19T20:45:21.972085+00:00", "up": true, "status_code": 200, "response_ms": 690.1}
```

```bash
curl http://localhost:8000/monitors
curl http://localhost:8000/monitors/1
curl -X DELETE http://localhost:8000/monitors/1
```

A private target is refused:

```bash
curl -X POST http://localhost:8000/monitors \
  -H "Content-Type: application/json" \
  -d '{"name": "internal", "url": "http://localhost:8000"}'
```
```json
{"detail": "URL must point to a public host"}
```

## Observability

**Metrics.** `/metrics` exposes the default HTTP metrics (`http_requests_total`, `http_request_duration_seconds`) plus two custom ones:

- `monitor_up{id,name}`: 1 if the last check succeeded, 0 otherwise
- `monitor_check_seconds{id,name}`: histogram of check latency

The Grafana dashboard is provisioned automatically and shows target status, request rate, p95 latency, error responses and check latency.

**Logs.** Every request and event is logged as one JSON line on stdout, with the trace id attached:

```json
{"monitor_id": 1, "url": "https://github.com/", "up": true, "status_code": 200, "response_ms": 690.1, "event": "monitor_checked", "level": "info", "timestamp": "2026-12-19T20:45:22.662315Z", "trace_id": "437f6535c3ae4b2bf8e77ffdf3168f31", "span_id": "37944041a9676196"}
```

**Tracing.** OpenTelemetry instruments FastAPI and httpx, and spans are sent over OTLP to Jaeger. A call to `/monitors/{id}/check` shows up as one trace with a child span for the outgoing request to the target. Tracing export is enabled when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.

## Security

- **SAST:** Bandit and Semgrep run on every push and PR, plus a Trivy scan of the repository (dependencies, secrets, misconfigurations).
- **Image scan:** Trivy scans the built image for HIGH/CRITICAL CVEs.

Semgrep, the ZAP FAIL rules and both Trivy scans (fixable HIGH/CRITICAL only) fail the pipeline when they find something.
- **DAST:** OWASP ZAP runs an API scan against the running container using the OpenAPI spec.

Reports are uploaded as artifacts on each workflow run (`sast-reports`, `trivy-image-report`, `dast-report`).

The container runs as a non-root user, and in Kubernetes the pod has a read-only root filesystem with all capabilities dropped.

## Screenshots

**Grafana dashboard**: target status, request rate, p95 latency, errors and check latency

![Grafana dashboard](docs/screenshots/grafana-dashboard.png)

**Prometheus**: `monitor_up` per target and request rate per route

![Prometheus](docs/screenshots/prometheus.png)

**Jaeger**: a check request with the child span for the outgoing call

![Jaeger trace](docs/screenshots/jaeger-trace.png)

**JSON logs** with `trace_id` and `span_id`

![Logs](docs/screenshots/logs.png)

**Metrics endpoint**

![Metrics](docs/screenshots/metrics.png)

**CI/CD run on main**

![GitHub Actions](docs/screenshots/github-actions.png)

**Security scans**: Bandit, Semgrep, Trivy and the OWASP ZAP report

![Scan results](docs/screenshots/scans.png)

![ZAP report](docs/screenshots/zap-report.png)

**Kubernetes (kind)** running the image from Docker Hub

![Kubernetes](docs/screenshots/kubernetes.png)

**Docker Hub image**

![Docker Hub](docs/screenshots/dockerhub-pull.png)

**Swagger UI**

![Swagger](docs/screenshots/swagger.png)

## Kubernetes (kind)

```bash
kind create cluster --name uptime --config kind-config.yaml
docker build -t uptime-monitor:latest .
kind load docker-image uptime-monitor:latest --name uptime
kubectl apply -k k8s
kubectl -n uptime rollout status deploy/uptime-monitor
```

The service is exposed on NodePort 30080, mapped to http://localhost:30080 by the kind config.

```bash
curl http://localhost:30080/health
kubectl -n uptime get pods,svc
kubectl -n uptime logs deploy/uptime-monitor
kubectl -n uptime port-forward svc/jaeger 16686:16686
```

To run the Docker Hub image instead of the local one:

```bash
kubectl -n uptime set image deploy/uptime-monitor api=hadil003/uptime-monitor:latest
```

Delete the cluster with `kind delete cluster --name uptime`.

> If kubectl fails with `x509: certificate signed by unknown authority` on Windows, an antivirus with HTTPS scanning (Avast, AVG...) is intercepting the connection to the cluster. Add an exception for `127.0.0.1` or run kubectl inside the node: `docker exec uptime-control-plane kubectl get pods -A`.

## CI/CD

`.github/workflows/ci-cd.yml` runs on every push and pull request to `main`:

1. **Lint & test**: ruff, pytest with coverage
2. **SAST**: Bandit, Semgrep, Trivy filesystem scan
3. **Build image**: Docker build and Trivy image scan
4. **DAST**: start the container and scan it with OWASP ZAP
5. **Push to Docker Hub**: only on `main`, tagged `latest` and the short commit SHA
6. **Deploy to kind**: create a cluster in the runner, deploy the manifests and run a smoke test

Pushing to Docker Hub requires two repository secrets: `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (an access token from Docker Hub > Account settings > Personal access tokens).

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `SERVICE_NAME` | `uptime-monitor` | Service name in logs and traces |
| `LOG_LEVEL` | `INFO` | Log level |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | OTLP HTTP endpoint, e.g. `http://jaeger:4318` |
