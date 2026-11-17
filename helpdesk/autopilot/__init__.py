"""Lean unattended WeCom answering loop.

One process: watch enabled groups -> collect student questions (text + photos)
-> DeepSeek answer with the ANSWER course skills -> send in the same group.
Every step persists its state in SQLite and is retried with backoff, so a
failure in one group or one question never stops the others, and a restart
continues where it left off.
"""
