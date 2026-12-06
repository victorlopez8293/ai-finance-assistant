from fastapi import FastAPI
from app.plaid_service import get_plaid_status
from app.plaid_client import create_link_token

app = FastAPI()

@app.get("/")
def home():
    return {"status": "AI Finance Assistant Running"}

@app.get("/plaid-status")
def plaid_status():
    return get_plaid_status()

@app.get("/create-link-token")
def link_token():
    return create_link_token()