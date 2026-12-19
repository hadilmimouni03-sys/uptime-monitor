# Uptime Monitor API – Final Report

## 1. Project overview

The service is a small uptime monitor: users register URLs, trigger checks, and get back whether each target is up, its HTTP status and its response time. I picked this subject because it fits the DevOps theme. The application is a monitoring tool itself, so its custom metrics (target status, check latency) give a dashboard that actually means something, and the outgoing HTTP calls produce traces with more than one span.

The backend logic is in `app/main.py` (about 130 lines). The IP-pinned HTTP client is in `app/safe_http.py`, and logging, metrics and tracing setup is in `app/observability.py`.

## 2. Architecture

```
               +-------------------------+
  client ----> |  FastAPI (uvicorn)      | ----> target websites (httpx)
               |  /monitors, /check ...  |
               +-----+-----------+-------+
                     |           |
          /metrics   |           |  OTLP/HTTP
                     v           v
               Prometheus      Jaeger
                     |
                     v
                  Grafana
```

- **API:** FastAPI with Pydantic validation, monitors kept in memory (last 20 checks per monitor).
- **Checks:** httpx with a 5 s timeout, no redirect following.
- **Packaging:** multi-stage Docker image based on `python:3.12-slim`, running as a non-root user.
- **Local stack:** Docker Compose starts the API, Prometheus, Grafana and Jaeger.
- **Kubernetes:** kind cluster with a namespace, ConfigMap, Deployment, NodePort Service and a Jaeger deployment, applied with kustomize.

## 3. Tools

| Area | Tool |
|------|------|
| Language / framework | Python 3.12, FastAPI |
| Tests | pytest, respx (mocks outgoing HTTP), pytest-cov |
| Lint | ruff |
| CI/CD | GitHub Actions |
| Registry | Docker Hub |
| Metrics | prometheus-fastapi-instrumentator, Prometheus, Grafana |
| Logs | structlog (JSON) |
| Tracing | OpenTelemetry, Jaeger |
| SAST | Bandit, Semgrep, Trivy (fs) |
| DAST | OWASP ZAP API scan |
| Kubernetes | kind, kubectl, kustomize |
| Project management | GitHub Issues, Projects board, pull requests |

## 4. CI/CD pipeline

Every push and pull request to `main` runs the workflow:

1. Lint and unit tests (with coverage)
2. SAST: Bandit, Semgrep and a Trivy filesystem scan, run in parallel with the tests
3. Docker build and Trivy image scan
4. DAST: the image is started in the runner and scanned by ZAP using the OpenAPI spec
5. Push to Docker Hub (only on `main`), tagged `latest` and with the commit SHA
6. Deployment to a kind cluster created inside the runner, followed by a smoke test (`/health`, create monitor, run check, read `/metrics`)

The image is built once and passed between jobs as an artifact, so the image that is scanned is the same one that gets pushed and deployed.

## 5. Observability

- **Metrics:** default HTTP metrics (request count, duration histogram) plus `monitor_up` and `monitor_check_seconds`, labelled by monitor id and name. The Grafana dashboard is provisioned from the repo.
- **Logs:** one JSON line per request (method, path, status, duration) and per event (monitor created, rejected, checked, deleted). Unhandled errors are logged with their stack trace.
- **Tracing:** FastAPI and httpx are instrumented, so a check request produces a server span and a child client span for the call to the target. The `trace_id` is added to every log line, which lets me go from a log entry to the trace in Jaeger.

## 6. Security

- **SSRF protection:** an API that fetches user-supplied URLs can be abused to reach internal services (`localhost`, cluster IPs, cloud metadata at `169.254.169.254`). The hostname is resolved and rejected unless every address is globally routable (IPv4-mapped IPv6 addresses are unwrapped first). A first version validated the host and then let httpx resolve it again, which left a DNS rebinding window: the DNS answer could change between the check and the request. The fix in `app/safe_http.py` resolves once, validates, and connects to that exact IP while keeping the original hostname in the `Host` header and for TLS SNI, so certificates are still verified. Redirects are not followed and proxy environment variables are ignored.
- **SAST:** Bandit and Semgrep (p/python, p/security-audit) reported no findings on the final code.
- **DAST:** the first ZAP API scan passed 118 rules but raised 2 warnings: missing `X-Content-Type-Options` and `Cross-Origin-Resource-Policy` headers. I added a middleware that sets these (plus `X-Frame-Options` and `Cache-Control`), and the re-scan passed 120 rules with no warnings. The rules file `.zap/rules.tsv` now marks these checks as FAIL, so a regression breaks the pipeline.
- **Dependencies and image:** Trivy scans the repository (dependencies, secrets, Kubernetes and Dockerfile misconfigurations) and the built image. At first it only reported: a run on main showed 3 HIGH CVEs in Starlette 0.41.3 and 3 HIGH misconfigurations in the Jaeger manifest while the pipeline stayed green. I upgraded the dependencies, gave Jaeger a restricted security context, and set `exit-code: 1` on both scans so fixable HIGH/CRITICAL findings now fail the build.
- **Container and cluster hardening:** non-root user, read-only root filesystem, all Linux capabilities dropped, no privilege escalation, seccomp `RuntimeDefault`, CPU/memory limits, for both the API and Jaeger.

## 7. Kubernetes setup

kind runs a single-node cluster. The kind config maps NodePort 30080 to the host, so the API is reachable on `localhost:30080` without port-forwarding. The Deployment has readiness and liveness probes on `/health` and gets its configuration (service name, log level, OTLP endpoint) from a ConfigMap. Jaeger runs in the same namespace, and the API sends traces to it through its Service.

## 8. Evidence

Screenshots of the Grafana dashboard, Prometheus, a Jaeger trace, JSON logs, the pipeline run, the scan reports, the kind deployment and the Docker Hub image are in `docs/screenshots/` and in the README. The raw reports (Bandit, Semgrep, Trivy, ZAP) are attached to every workflow run as artifacts.

## 9. Lessons learned

- **Middleware order matters.** At first the request logs had no `trace_id`. The logging middleware was registered after the OpenTelemetry one, so it ran outside the span. Changing the registration order fixed it.
- **Metric label design.** The first version labelled metrics only by monitor name. Two monitors with the same name would have shared one time series, and deleting one would have removed the other's data. Adding the id as a label fixed it.
- **Real-world HTTP is messy.** Some sites (Wikipedia, for example) return 403 to clients without a proper User-Agent, which made healthy sites look down. Sending an explicit User-Agent reduced false negatives.
- **Local environment surprises.** On my Windows machine, kubectl could not connect to the kind cluster because the antivirus HTTPS scanning was replacing the API server certificate. Recognising the Avast issuer on the certificate made the cause obvious.
- **Validating input is not enough if it can change.** My first SSRF check resolved the hostname, approved it, and then httpx resolved it again for the real request. Testing against sites with expired, self-signed and wrong-host certificates confirmed that pinning the IP did not weaken TLS verification.
- **A scan that never fails is only a report.** Trivy found CVEs for several runs and nobody noticed because the job stayed green. Security checks need an exit code to work as gates.
- **DAST finds things SAST cannot.** Bandit and Semgrep were clean, but ZAP still found missing security headers, because that is a property of the running service, not of the source code.
- **Mocking external calls.** Mocking HTTP with respx and DNS with a fake `getaddrinfo` keeps the tests fast and independent of the network, which matters in CI.

Possible improvements: persistent storage (PostgreSQL), a background scheduler for periodic checks, alerting with Alertmanager, and a deployment to a managed Kubernetes service.
