import os
from pathlib import Path
from dotenv import load_dotenv
from google import genai

env_path = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=env_path, override=True)

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

models = client.models.list()

print("\n=== Available models that support generateContent ===\n")
for m in models:
    # Some SDK versions expose supported actions differently; we guard safely.
    supported = getattr(m, "supported_actions", None) or getattr(
        m, "supportedMethods", None)
    if supported and any("generateContent" in str(x) for x in supported):
        print(m.name)
