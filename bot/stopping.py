from bot.session import close_http_session, gpt, logging, msg_store


_stopped = False


def stopping():
    """
    Shut down cleanly. Safe to call more than once: `/restart` calls it from
    inside a handler, and `main` calls it again on the way out.
    """
    global _stopped
    if _stopped:
        return
    _stopped = True

    try:
        from x.sync import stop as stop_mirror
        stop_mirror()
    except Exception:
        logging.exception('Could not stop the X mirror cleanly')

    msg_store.stop_autosave()
    msg_store.save()
    logging.info('Stopping bot')


async def aclose():
    """Close async clients while the event loop is still running."""
    try:
        await close_http_session()
    except Exception:
        logging.exception('Could not close HTTP session cleanly')
    try:
        await gpt.close()
    except Exception:
        logging.exception('Could not close LLM client cleanly')
