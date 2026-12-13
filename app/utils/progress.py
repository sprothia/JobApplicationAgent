"""Live progress from inside tools, shown in the chat while a tool runs."""

from langgraph.config import get_stream_writer


def progress(text: str, counter: bool = False):
    """Show a progress line, e.g. "Checking job boards… 40/289".

    counter=True lines replace each other on one line; other lines stay (e.g. a board that failed).
    Goes through LangGraph's stream, so whatever shows the chat (terminal now, Telegram later) gets it.
    """
    try:
        write = get_stream_writer()
    except RuntimeError:  # called outside the agent, e.g. in a test
        if not counter:
            print(text)
        return
    write({"text": text, "counter": counter})
