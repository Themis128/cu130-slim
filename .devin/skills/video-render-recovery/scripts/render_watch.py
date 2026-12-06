"""render_watch.py — one-shot check that pending video renders actually fired.

Run inside the social-api container:

    docker exec -i social-api python - \
        < .devin/skills/video-render-recovery/scripts/render_watch.py

Checks every draft post carrying ``meta_data.pending_video_task``:
Celery task state, ComfyUI queue depth, and the stack-ops sleeper state.

Exit 0 = healthy (tasks pending/in-flight/succeeded, comfyui awake).
Exit 1 = attention needed (task FAILURE, comfyui stopped, post failed).
"""

import asyncio
import json
import os
import sys
import urllib.request

import asyncpg


def _get_json(url: str, timeout: float = 10.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:  # noqa: BLE001
        return {"_error": str(exc)[:120]}


async def _posts_with_pending_render(dsn: str):
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            """
            SELECT id::text, status::text, failure_reason,
                   created_at, updated_at, meta_data::text AS md
            FROM posts
            WHERE status = 'draft'
              AND meta_data->>'pending_video_task' IS NOT NULL
            ORDER BY updated_at DESC
            """
        )
    finally:
        await conn.close()
    out = []
    for r in rows:
        meta = json.loads(r["md"] or "{}")
        out.append(
            {
                "id": r["id"],
                "status": r["status"],
                "failure_reason": r["failure_reason"],
                "created_at": str(r["created_at"]),
                "task_id": meta.get("pending_video_task"),
                "dispatched_at": meta.get("video_render_dispatched_at"),
                "infra_retries": meta.get("video_render_infra_retries"),
                "pipeline": meta.get("video_pipeline"),
            }
        )
    return out


async def main() -> int:
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    posts = await _posts_with_pending_render(dsn)

    from app.worker.celery_app import celery_app

    queue = _get_json("http://comfyui:8000/queue")
    running = len(queue.get("queue_running") or []) if "_error" not in queue else -1
    pending = len(queue.get("queue_pending") or []) if "_error" not in queue else -1

    status_doc = _get_json("http://stack-ops:8787/status")
    comfy = status_doc.get("comfyui") or {}

    print(f"comfyui: state={comfy.get('state')} keepawake_s={comfy.get('keepawake_s')} "
          f"queue_running={running} queue_pending={pending}")
    if "_error" in queue:
        print(f"comfyui /queue error: {queue['_error']}")

    attention = False
    for p in posts:
        res = celery_app.AsyncResult(p["task_id"])
        state = res.status
        detail = ""
        if res.ready():
            detail = f"result={str(res.result)[:100]}"
            if not res.successful():
                attention = True
        elif comfy.get("state") == "stopped":
            attention = True
        print(
            f"post {p['id'][:8]} task={str(p['task_id'])[:8]} state={state} "
            f"dispatched={p['dispatched_at']} infra={p['infra_retries']} "
            f"pipeline={p['pipeline']} {detail}"
        )

    if not posts:
        print("no draft posts with pending_video_task")

    if comfy.get("state") == "stopped":
        attention = True
        print("ATTENTION: comfyui is stopped — renders will DNS-fail")

    if attention:
        print("VERDICT: attention needed")
        return 1
    print("VERDICT: ok")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
