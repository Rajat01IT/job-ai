from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse


class MockPortalServer:
    """Local HTTP server hosting realistic Greenhouse, Lever, Ashby, and edge-case mock portals."""

    def __init__(self) -> None:
        self.submissions: list[dict[str, Any]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_html(self, status: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/greenhouse/apply":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <h1>Acme AI — Software Engineer (Greenhouse)</h1>
                        <form id="application_form" action="/greenhouse/submit" method="post" enctype="multipart/form-data">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" type="text" required>
                          <label for="last_name">Last Name *</label><input id="last_name" name="last_name" type="text" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <label for="phone">Phone *</label><input id="phone" name="phone" type="tel" required>
                          <label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>
                          <label for="cover_letter_file">Cover Letter</label><input id="cover_letter_file" name="cover_letter_file" type="file">
                          <label for="linkedin">LinkedIn Profile</label><input id="linkedin" name="linkedin" type="url">
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/missing-question":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <h1>Acme AI — ML Engineer (Greenhouse)</h1>
                        <form id="application_form" action="/greenhouse/submit" method="post" enctype="multipart/form-data">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" type="text" required>
                          <label for="last_name">Last Name *</label><input id="last_name" name="last_name" type="text" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <label for="phone">Phone *</label><input id="phone" name="phone" type="tel" required>
                          <label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>
                          <label for="ctc">Expected CTC in LPA *</label><input id="ctc" name="expected_ctc" type="text" required>
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/captcha":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <form id="application_form" action="/greenhouse/submit" method="post">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
                          <div class="g-recaptcha" data-sitekey="mock-key">CAPTCHA Widget</div>
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/otp":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <h2>Enter verification code (OTP)</h2>
                        <form id="application_form" action="/greenhouse/submit" method="post">
                          <label for="otp">Verification Code</label><input id="otp" autocomplete="one-time-code" required>
                          <button id="submit_app" type="submit">Verify</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/consent":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <form id="application_form" action="/greenhouse/submit" method="post">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <label><input type="checkbox" name="privacy_consent" required> I agree to the privacy policy *</label>
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/fail-500":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <form id="application_form" action="/greenhouse/error-endpoint" method="post">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/silent-no-confirm":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <form id="application_form" action="/greenhouse/ambiguous" method="post">
                          <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <button id="submit_app" type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/lever/apply":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <h1>Beta Labs — Python Developer (Lever)</h1>
                        <form class="application-form" action="/lever/submit" method="post" enctype="multipart/form-data">
                          <label for="full_name">Full name *</label><input id="full_name" name="name" type="text" required>
                          <label for="email">Email *</label><input id="email" name="email" type="email" required>
                          <label for="phone">Phone *</label><input id="phone" name="phone" type="tel" required>
                          <label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>
                          <label for="comments">Cover Letter / Comments</label><textarea id="comments" name="comments"></textarea>
                          <button class="postings-btn-submit" type="submit">Submit application</button>
                        </form></body></html>""",
                    )
                elif path == "/ashby/apply":
                    self._send_html(
                        200,
                        """<!doctype html><html><body>
                        <h1>Gamma AI — Junior ML Engineer (Ashby)</h1>
                        <form action="/ashby/submit" method="post" enctype="multipart/form-data">
                          <label for="sys_name">Name *</label><input id="sys_name" name="_systemfield_name" type="text" required>
                          <label for="sys_email">Email *</label><input id="sys_email" name="_systemfield_email" type="email" required>
                          <label for="sys_phone">Phone *</label><input id="sys_phone" name="_systemfield_phone" type="tel" required>
                          <label for="sys_resume">Resume *</label><input id="sys_resume" name="_systemfield_resume" type="file" required>
                          <button type="submit">Submit Application</button>
                        </form></body></html>""",
                    )
                elif path == "/greenhouse/confirmation":
                    self._send_html(
                        200,
                        "<!doctype html><html><body><h1>Thank you for applying!</h1><p>Your application has been submitted. Confirmation ID: GH-90421</p></body></html>",
                    )
                elif path == "/lever/thanks":
                    self._send_html(
                        200,
                        "<!doctype html><html><body><h1>Application submitted</h1><p>Thank you for applying to Beta Labs. Reference ID: LV-7731</p></body></html>",
                    )
                elif path == "/ashby/confirmation":
                    self._send_html(
                        200,
                        "<!doctype html><html><body><h1>Application Received</h1><p>We have received your application. Application ID: ASH-5510</p></body></html>",
                    )
                else:
                    self._send_html(404, "<h1>Not Found</h1>")

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                server_ref.submissions.append({"path": path, "bytes": len(raw_body)})

                if path == "/greenhouse/submit":
                    self.send_response(303)
                    self.send_header("Location", "/greenhouse/confirmation")
                    self.end_headers()
                elif path == "/lever/submit":
                    self.send_response(303)
                    self.send_header("Location", "/lever/thanks")
                    self.end_headers()
                elif path == "/ashby/submit":
                    self.send_response(303)
                    self.send_header("Location", "/ashby/confirmation")
                    self.end_headers()
                elif path == "/greenhouse/error-endpoint":
                    self._send_html(500, "<html><body><h1>Internal Server Error</h1><p>Submission failed.</p></body></html>")
                elif path == "/greenhouse/ambiguous":
                    self._send_html(200, "<html><body><p>Form processed. Review status later.</p></body></html>")
                else:
                    self._send_html(404, "<h1>Not Found</h1>")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "MockPortalServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
