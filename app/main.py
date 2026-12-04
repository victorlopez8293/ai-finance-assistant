from fastapi import FastAPI
from app.plaid_service import get_plaid_status

app = FastAPI()

@app.get("/")
def home():
    return {"status": "AI Finance Assistant Running"}

@app.get("/plaid-status")
def plaid_status():
    return get_plaid_status()