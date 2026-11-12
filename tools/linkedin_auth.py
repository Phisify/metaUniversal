"""One-off LinkedIn login for the Phisify company page. Run on your laptop, not the droplet.

  1. In your LinkedIn app's Auth tab, add this redirect URL:  http://localhost:8765/callback
  2. python3 tools/linkedin_auth.py
  3. Paste the client ID and secret when asked, approve in the browser, copy what it prints into the droplet's .env
"""
import http.server
import json
import secrets
import threading
import urllib.parse
import urllib.request
import webbrowser

PORT = 8765
REDIRECT = f"http://localhost:{PORT}/callback"
SCOPES = "w_organization_social"


def main():
    client_id = input("LinkedIn client ID: ").strip()
    client_secret = input("LinkedIn client secret: ").strip()
    state = secrets.token_urlsafe(24)
    result: dict = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not self.path.startswith("/callback"):
                self.send_response(404); self.end_headers(); return
            if q.get("state", [""])[0] != state:
                result["error"] = "state mismatch, run the script again"
            elif "error" in q:
                result["error"] = f"{q['error'][0]}: {q.get('error_description', [''])[0]}"
            else:
                result["code"] = q.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            msg = "Done. Go back to the terminal." if "code" in result else f"Failed: {result.get('error')}"
            self.wfile.write(f"<h2 style='font-family:sans-serif'>{msg}</h2>".encode())
            done.set()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("localhost", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    url = "https://www.linkedin.com/oauth/v2/authorization?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "state": state,
        "scope": SCOPES,
    })
    print("\nOpening LinkedIn. Log in as an admin of the Phisify page and click Allow.")
    print("If the browser doesn't open, paste this link into it:\n" + url + "\n")
    webbrowser.open(url)
    done.wait(timeout=300)
    server.shutdown()

    if "code" not in result:
        raise SystemExit(f"Login failed: {result.get('error', 'timed out after 5 minutes')}")

    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": REDIRECT,
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode()
    req = urllib.request.Request("https://www.linkedin.com/oauth/v2/accessToken", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            token = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Token exchange failed: {e.code} {e.read().decode()[:300]}")

    print("Success. Put these in the droplet's .env:\n")
    print(f"LINKEDIN_ACCESS_TOKEN={token['access_token']}")
    if token.get("refresh_token"):
        print(f"LINKEDIN_REFRESH_TOKEN={token['refresh_token']}")
    print(f"LINKEDIN_CLIENT_ID={client_id}")
    print(f"LINKEDIN_CLIENT_SECRET={client_secret}")
    print("LINKEDIN_AUTHOR=urn:li:organization:<number from your page's admin URL>")
    days = int(token.get("expires_in", 0)) // 86400
    print(f"\nAccess token lasts {days} days." + ("" if token.get("refresh_token") else
          " No refresh token was issued, so run this script again before then."))
    print(f"Granted scopes: {token.get('scope', '?')}")


if __name__ == "__main__":
    main()
