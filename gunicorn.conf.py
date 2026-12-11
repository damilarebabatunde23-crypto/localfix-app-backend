# Gunicorn production tuning for Render + Supabase Session Pooler
# Automatically loaded by Gunicorn from the project root directory.
worker_class = "gthread"
workers = 1
threads = 4
timeout = 60
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
