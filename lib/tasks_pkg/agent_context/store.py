"""CP-001B internal rev-CAS seam for the raw conversation rewrite.

The checkpoint apply path must guard its whole-row rewrite with the
conversation's server-issued monotonic ``rev`` (bumped by the
``conversations_rev_bump_trg`` trigger on every genuine messages change) —
never ``updated_at``, and never with an unconditional fallback. This module
is the single place that speaks that SQL. It lives OUTSIDE
``lib/tasks_pkg/persistence_store.py`` (frozen for CP-001B) and mirrors its
lazy-import style so the module stays import-light.
"""

from __future__ import annotations

from lib.log import get_logger

logger = get_logger(__name__)

__all__ = [
    'load_raw_conversation',
    'load_transcript_archive',
    'cas_rewrite_conversation',
]


def load_raw_conversation(conv_id):
    """Return ``(messages, rev)`` for the conversation, or ``None``.

    Read-only. ``rev`` is the ONLY compare-and-swap token this seam accepts.
    A missing row yields ``None``; an unparseable body yields an empty list
    with the row's rev (the caller's scope verification then fails closed).
    """
    import json
    from lib.database import DOMAIN_CHAT, get_thread_db
    db = get_thread_db(DOMAIN_CHAT)
    row = db.execute(
        'SELECT messages, rev FROM conversations WHERE id=? AND user_id=1',
        (conv_id,),
    ).fetchone()
    if not row:
        return None
    raw = row['messages'] if 'messages' in row.keys() else row[0]
    rev = row['rev'] if 'rev' in row.keys() else row[1]
    try:
        messages = json.loads(raw or '[]')
        if not isinstance(messages, list):
            messages = []
    except (ValueError, TypeError) as e:
        logger.warning('[AgenticContext:Store] raw parse failed conv=%s: %s',
                       (conv_id or '')[:8], e)
        messages = []
    return messages, int(rev or 0)


def load_transcript_archive(archive_id, conv_id) -> list | None:
    """Read one transcript archive only when both archive and conversation match.

    This is deliberately a narrow read seam: an archive id alone is never a
    sufficient authority to retrieve another conversation's retained history.
    """
    import json
    from lib.database import DOMAIN_CHAT, get_thread_db

    db = get_thread_db(DOMAIN_CHAT)
    row = db.execute(
        'SELECT messages_json FROM transcript_archive WHERE id=? AND conv_id=?',
        (archive_id, conv_id),
    ).fetchone()
    if not row:
        return None
    try:
        raw = row['messages_json'] if 'messages_json' in row.keys() else row[0]
    except (AttributeError, IndexError, KeyError, TypeError):
        return None
    try:
        messages = json.loads(raw or '[]')
    except (ValueError, TypeError) as e:
        logger.warning('[AgenticContext:Store] archive parse failed id=%s: %s',
                       archive_id, e)
        return None
    return messages if isinstance(messages, list) else None


def cas_rewrite_conversation(conv_id, messages, expected_rev) -> int:
    """Single-shot rev-guarded overwrite of the raw conversation.

    Writes ONLY if the row's current ``rev`` still equals ``expected_rev``;
    0 affected rows means a concurrent writer won and the caller decides
    the bounded retry / DEGRADED outcome. ``rev`` never appears in ``SET``
    — the bump trigger owns it. There is NO unconditional fallback.

    On a landed write the ``msg_count``/``search_text`` projection and the
    FTS index are refreshed: the rewrite changes the searchable body, so a
    stale index would keep pointing at replaced content (same discipline as
    the settle-time reconcile in ``manager._sync``). Returns the
    affected-row count.
    """
    import time
    from lib.conversations import build_search_text, update_conversation_fts
    from lib.database import DOMAIN_CHAT, get_thread_db, json_dumps_pg
    db = get_thread_db(DOMAIN_CHAT)
    messages_json = json_dumps_pg(messages)
    search_text = build_search_text(messages)
    now_ms = int(time.time() * 1000)
    cur = db.execute(
        'UPDATE conversations SET messages=?, updated_at=?, msg_count=?, '
        'search_text=? WHERE id=? AND user_id=1 AND rev=?',
        (messages_json, now_ms, len(messages), search_text, conv_id,
         int(expected_rev)),
    )
    db.commit()
    affected = getattr(cur, 'rowcount', None)
    affected = affected if affected is not None else 0
    if affected:
        # Projections ride a SECOND commit: the pool rolls back any
        # uncommitted work on release (``_pool_put`` → ``rollback()``),
        # so an FTS / row-store mirror left uncommitted never lands.
        # Failure here only costs the derived projections — the CAS write
        # above is already durable. ``dual_write_conv`` itself never
        # raises (a rare partial backfill converges on the next
        # dual-write, which is an idempotent delete-then-insert); the
        # rollback below covers the FTS update and the commit itself.
        try:
            update_conversation_fts(db, conv_id, search_text)
            # Phase 5 dual-write (flag-gated): mirror the landed rewrite
            # into conversation_messages rows, or the row-backed read
            # cutover would keep serving the replaced unit.
            from lib.database.messages_rows import dual_write_conv
            dual_write_conv(db, conv_id, messages, now_ms=now_ms)
            db.commit()
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            logger.debug('[AgenticContext:Store] projection commit skipped '
                         'conv=%s: %s', (conv_id or '')[:8], e)
    return affected
