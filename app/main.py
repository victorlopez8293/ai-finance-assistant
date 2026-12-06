from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pathlib import Path

from app.plaid_service import get_plaid_status
from app.plaid_client import create_link_token

app = FastAPI()
@app.get("/", response_class=HTMLResponse)
def index():
    html_file = Path(__file__).parent / "templates" / "index.html"
    return html_file.read_text()

@app.get("/plaid-status")
def plaid_status():
    return get_plaid_status()

@app.get("/create-link-token")
def link_token():
    return create_link_token()