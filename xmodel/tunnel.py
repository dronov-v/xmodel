"""Run a temporary HTTPS tunnel for the loopback image endpoint."""

import re
import subprocess
from pathlib import Path

from .config import ROOT, load_config, required, setting


def main():
    load_config()
    address_file = ROOT / Path(required("MEDIA_TUNNEL_URL_FILE"))
    address_file.unlink(missing_ok=True)
    cloudflared = ROOT / "bin" / "cloudflared"
    target = f"http://127.0.0.1:{int(setting('MEDIA_PORT', '8769'))}"
    with subprocess.Popen(
        [str(cloudflared), "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", target],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    ) as process:
        try:
            for line in process.stdout:
                print(line.rstrip(), flush=True)
                match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if match:
                    temporary = address_file.with_suffix(".tmp")
                    temporary.write_text(match[0] + "\n", encoding="utf-8")
                    temporary.replace(address_file)
        finally:
            address_file.unlink(missing_ok=True)
    raise SystemExit(process.returncode)


if __name__ == "__main__":
    main()


