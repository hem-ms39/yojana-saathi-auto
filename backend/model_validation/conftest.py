"""Keep model validation offline: blank every external-service setting before imports.

Real environment variables override the repo-root .env, so a developer's local keys
are never picked up here.
"""
import os

for key in [
    "GROQ_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "QDRANT_URL", "QDRANT_API_KEY",
    "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_KEY",
    "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
]:
    os.environ[key] = ""
