"""Authentication, authorisation, upload validation, audit (docs/04 §2).

passwords.py holds the hashing and policy primitives. The Flask-layer
enforcement that uses them — request hooks, CSRF, login_required — is in
app/web/guards.py, because it depends on the request and session objects
and docs/04 §3 keeps that in the web layer.
"""
