# xmodel

The Telegram bot runs on Ubuntu as the user unit `xmodel.service`. The user units `xmodel-origin.service` and `xmodel-media.service` serve archived media over HTTPS.

- Use `.venv/bin/python -m compileall -q xmodel` for syntax checks. Test Buffer publication with a mock unless an administrator approves a specific live post.
- Keep runtime credentials, SQLite, uploaded media and transfer artifacts outside Git. Their local settings and data are in `.env` and `data/`.
- The existing release journal reports Git activity on `main`. Use a clear commit subject and optionally add `Release-Note` and `Release-Check` trailers. Push with `git push origin main`: the journal reads the `origin/main` reflog, and pushes made to an explicit URL are reported only as a fetch.

