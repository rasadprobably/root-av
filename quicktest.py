from google import genai

client = genai.Client(api_key="AIzaSyA311qB_vedLsM9ZS_F98uj2S0t7P2lN74")

resp = client.models.generate_content(
    model="gemini-1.5-flash",
    contents="Reply professionally: Hello, how can I assist you?"
)

print(resp.text)
