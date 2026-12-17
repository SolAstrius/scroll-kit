# SPDX-License-Identifier: Apache-2.0
"""``scroll-kit`` command line.

    scroll-kit new foo-dl --nid foo            a new source service, ready to fill in
                                             (SCROLL_KIT_BUILDER, _REGISTRY, _NAMESPACE,
                                              _S3_SECRET set the deployment names)
    scroll-kit maint http://foo-dl:8080 rebuild [--force] [--limit N] [--concurrency N] [--wait]
    scroll-kit maint http://foo-dl:8080 verify  [--limit N] [--concurrency N] [--wait]
    scroll-kit manifest http://foo-dl:8080
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import __version__

KIT_REQ = (f"scroll-kit @ https://github.com/SolAstrius/scroll-kit/releases/download/"
           f"v{__version__}/scroll_kit-{__version__}-py3-none-any.whl")


#: Deployment defaults for generated services. Set these in your shell to get
#: your own registry, namespace and secret names into every scaffold.
BUILDER = os.environ.get("SCROLL_KIT_BUILDER", "ghcr.io/astral-sh/uv:python3.13-bookworm-slim")
REGISTRY = os.environ.get("SCROLL_KIT_REGISTRY", "registry.example.invalid")
NAMESPACE = os.environ.get("SCROLL_KIT_NAMESPACE", "scroll")
S3_SECRET = os.environ.get("SCROLL_KIT_S3_SECRET", "scroll-s3")


def _files(name: str, nid: str, pkg: str, prefix: str) -> dict[str, str]:
    cls = "".join(p.capitalize() for p in pkg.split("_"))
    return {
        "pyproject.toml": f'''[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["{KIT_REQ}"]

[dependency-groups]
dev = ["pytest>=8.4", "pytest-asyncio>=1.2"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
pythonpath = ["."]
''',
        f"{pkg}/__init__.py": "",
        f"{pkg}/resolver.py": f'''"""{name}: urn:{nid}:"""

from __future__ import annotations

from pydantic_settings import SettingsConfigDict

from scroll_kit import Fetched, KitSettings, NotFound, Progress, Record, RegistryUrn, Resolver


class Settings(KitSettings):
    model_config = SettingsConfigDict(env_prefix="{prefix}", env_file=".env", extra="ignore")
    contact: str = "+https://example.invalid/{name}; mailto:you@example.invalid"


class {cls}Urn(RegistryUrn):
    nid = "{nid}"


class {cls}Resolver(Resolver[{cls}Urn]):
    urn_type = {cls}Urn
    service = "{name}"
    source = "{nid}"
    formats = ("txt",)
    settings_type = Settings

    async def fetch(self, urn: {cls}Urn, progress: Progress) -> Fetched[{cls}Urn]:
        progress(stage="asking_upstream")
        resp = await self.http.get(f"https://example.invalid/{{urn.nss()}}")
        if resp.status_code == 404:
            raise NotFound(f"no such item: {{urn}}", urn=urn.canonical())
        resp.raise_for_status()
        return Fetched(record=Record(title=urn.nss()), format="txt", body=resp.content)
''',
        f"{pkg}/main.py": f'''from scroll_kit import run, serve

from .resolver import {cls}Resolver

resolver = {cls}Resolver()
app = serve(resolver)

if __name__ == "__main__":
    run(resolver)
''',
        "tests/test_contract.py": f'''import httpx

from scroll_kit.testing import bind, check_resolver
from {pkg}.resolver import {cls}Resolver


def upstream(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"hello")


async def test_contract():
    r = bind({cls}Resolver(http=httpx.AsyncClient(transport=httpx.MockTransport(upstream))))
    await check_resolver(r, samples=["urn:{nid}:example"])
''',
        "Dockerfile": f'''FROM {BUILDER} AS builder
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY {pkg}/ {pkg}/
RUN uv sync --frozen --no-dev

FROM python:3.13-slim
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/{pkg} /app/{pkg}
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8080
CMD ["python", "-m", "{pkg}.main"]
''',
        "k8s/deployment.yaml": f'''apiVersion: apps/v1
kind: Deployment
metadata:
  name: {name}
  namespace: {NAMESPACE}
  labels: {{ app: {name} }}
spec:
  replicas: 1
  selector:
    matchLabels: {{ app: {name} }}
  template:
    metadata:
      labels: {{ app: {name} }}
    spec:
      imagePullSecrets:
        - name: registry-creds
      containers:
        - name: {name}
          image: {REGISTRY}/{name}:latest
          imagePullPolicy: Always
          ports:
            - containerPort: 8080
          env:
            - name: {prefix}S3_BUCKET
              valueFrom: {{ secretKeyRef: {{ name: {S3_SECRET}, key: s3-bucket }} }}
            - name: {prefix}S3_ENDPOINT
              valueFrom: {{ secretKeyRef: {{ name: {S3_SECRET}, key: s3-endpoint }} }}
            - name: AWS_ACCESS_KEY_ID
              valueFrom: {{ secretKeyRef: {{ name: {S3_SECRET}, key: s3-access-key }} }}
            - name: AWS_SECRET_ACCESS_KEY
              valueFrom: {{ secretKeyRef: {{ name: {S3_SECRET}, key: s3-secret-key }} }}
            - name: {prefix}OTEL_ENDPOINT
              value: "http://otel-collector:4317"
          readinessProbe:
            httpGet: {{ path: /health, port: 8080 }}
            initialDelaySeconds: 3
            periodSeconds: 10
          resources:
            requests: {{ cpu: 50m, memory: 64Mi }}
            limits: {{ memory: 256Mi }}
---
apiVersion: v1
kind: Service
metadata:
  name: {name}
  namespace: {NAMESPACE}
  labels: {{ app: {name} }}
spec:
  selector: {{ app: {name} }}
  ports:
    - port: 8080
      targetPort: 8080
''',
    }


def cmd_new(a: argparse.Namespace) -> int:
    name = a.name
    pkg = name.replace("-", "_")
    prefix = a.env_prefix or (pkg.upper() + "_")
    root = Path(a.path or name)
    if root.exists() and any(root.iterdir()):
        print(f"{root} exists and is not empty", file=sys.stderr)
        return 1
    for rel, text in _files(name, a.nid, pkg, prefix).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        print(f"wrote {p}")
    print(f"next: cd {root} && uv lock && uv run pytest")
    return 0


def _http(method: str, url: str) -> tuple[int, dict]:
    import httpx

    r = httpx.request(method, url, timeout=60.0)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {"text": r.text[:500]}


def cmd_maint(a: argparse.Namespace) -> int:
    base = a.url.rstrip("/")
    q = []
    if a.force:
        q.append("force=true")
    if a.limit:
        q.append(f"limit={a.limit}")
    if a.concurrency:
        q.append(f"concurrency={a.concurrency}")
    status, body = _http("POST", f"{base}/maintenance/{a.task}" + ("?" + "&".join(q) if q else ""))
    if status >= 400:
        print(json.dumps(body, indent=2))
        return 1
    if not a.wait:
        print(json.dumps(body, indent=2))
        return 0
    poll = body["poll"]
    while True:
        status, body = _http("GET", f"{base}{poll}")
        if status != 202:
            print(json.dumps(body, indent=2, ensure_ascii=False))
            return 0 if status == 200 else 1
        print(json.dumps(body.get("progress", {}), ensure_ascii=False), file=sys.stderr)
        time.sleep(5)


def cmd_manifest(a: argparse.Namespace) -> int:
    status, body = _http("GET", a.url.rstrip("/") + "/manifest")
    print(json.dumps(body, indent=2))
    return 0 if status == 200 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scroll-kit")
    sub = ap.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="scaffold a source service")
    n.add_argument("name")
    n.add_argument("--nid", required=True, help="the URN namespace it serves")
    n.add_argument("--env-prefix")
    n.add_argument("--path")
    n.set_defaults(fn=cmd_new)

    m = sub.add_parser("maint", help="run rebuild or verify on a running service")
    m.add_argument("url")
    m.add_argument("task", choices=["rebuild", "verify"])
    m.add_argument("--force", action="store_true")
    m.add_argument("--limit", type=int)
    m.add_argument("--concurrency", type=int, help="records worked on at once (default: the service's setting)")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_maint)

    f = sub.add_parser("manifest", help="print a service's manifest")
    f.add_argument("url")
    f.set_defaults(fn=cmd_manifest)

    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
