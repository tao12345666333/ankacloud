"""P0 vertical slice (design doc §7):

    create sandbox -> wait for `anka serve` health -> AnkaloopClient.remote()
    -> send one prompt -> print the NDJSON stream -> verify turn completed.

Run: uv run python scripts/p0_e2b_slice.py
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ankacloud.config import Config
from ankacloud.sandbox.e2b import E2BSandboxProvider

PROMPT = (
    "这是连通性测试。请运行 shell 命令 `echo anka-p0-ok` 并把它的输出原样包含在回复里，"
    "然后用一句话总结你当前的工作目录。"
)


async def main() -> None:
    config = Config()
    provider = E2BSandboxProvider(config)

    print("== creating sandbox (default template, runtime bootstrap) ==", flush=True)
    envs = config.sandbox_envs()
    anka_key = envs["ANKA_API_KEY"]
    sandbox = await provider.create(envs=envs, timeout=600)
    print(f"sandbox_id={sandbox.sandbox_id}", flush=True)
    print(f"agent_url={sandbox.agent_url}", flush=True)

    try:
        print("== waiting for anka serve health ==", flush=True)
        await sandbox.wait_ready(timeout=300)
        print("health ok", flush=True)

        headers = sandbox.traffic_headers
        if headers:
            print("using traffic access token header", flush=True)

        from ankaloop.client import AnkaloopClient

        async with AnkaloopClient.remote(
            sandbox.agent_url, api_key=anka_key, headers=headers
        ) as client:
            info = await client.health()
            print(f"client health: {info}", flush=True)

            session = await client.create_session(session_id="p0-test", cwd="/home/user")
            print(f"session created: {session.session_id}", flush=True)

            print("== prompt stream ==", flush=True)
            turn_id = None
            final_text: list[str] = []
            async for chunk in session.prompt_stream(PROMPT):
                meta = chunk.metadata or {}
                if meta.get("turn_id"):
                    turn_id = meta["turn_id"]
                frame_type = meta.get("type", chunk.chunk_type)
                if frame_type == "start":
                    print(f"[start] turn_id={turn_id} status={meta.get('status')}", flush=True)
                elif frame_type == "chunk":
                    final_text.append(chunk.content or "")
                elif frame_type == "tool":
                    event = meta.get("event") or meta.get("tool_event")
                    print(f"[tool] {event} {meta.get('tool_name')}", flush=True)
                elif frame_type == "error":
                    print(f"[error] frame={json.dumps(meta, ensure_ascii=False)}", flush=True)
                elif frame_type == "complete":
                    print(f"[complete] turn_id={turn_id} status={meta.get('status')}", flush=True)

        text = "".join(final_text)
        print("== final text ==", flush=True)
        print(text, flush=True)

        ok = "anka-p0-ok" in text
        print(f"\nP0 result: {'PASS' if ok else 'FAIL'} (turn_id={turn_id})", flush=True)
        if not ok:
            sys.exit(1)
    except Exception:
        # Dump bootstrap logs for debugging before re-raising.
        try:
            proc = await sandbox._sandbox.commands.run(
                "tail -n 80 /tmp/ankacloud-bootstrap.log 2>/dev/null || true", timeout=15
            )
            print("--- bootstrap/serve log tail ---", flush=True)
            print(proc.stdout or "(empty)", flush=True)
        except Exception:
            pass
        raise
    finally:
        print("== killing sandbox ==", flush=True)
        try:
            await sandbox.kill()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())