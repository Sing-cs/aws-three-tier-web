import os
import socket
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, create_engine, func, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is required")
    return url


engine = create_engine(
    get_database_url(),
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=5,
    max_overflow=10,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


class Note(Base):
    __tablename__ = "notes"

    id = Column(Integer, primary_key=True, index=True)
    body = Column(String(255), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class NoteCreate(BaseModel):
    body: str = Field(min_length=1, max_length=255)


class NoteOut(BaseModel):
    id: int
    body: str


class HealthOut(BaseModel):
    status: str
    db: str
    host: str


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield
    engine.dispose()


app = FastAPI(title="3-Tier Demo API", lifespan=lifespan)


@app.get("/api/health", response_model=HealthOut)
def health():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"database unavailable: {exc}") from exc
    return HealthOut(status="ok", db="connected", host=socket.gethostname())


@app.get("/api/notes", response_model=list[NoteOut])
def list_notes():
    with SessionLocal() as db:
        rows = db.query(Note).order_by(Note.id.desc()).limit(50).all()
        return [NoteOut(id=row.id, body=row.body) for row in rows]


@app.post("/api/notes", response_model=NoteOut, status_code=201)
def create_note(payload: NoteCreate):
    cleaned = payload.body.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="body cannot be blank")

    with SessionLocal() as db:
        note = Note(body=cleaned)
        db.add(note)
        db.commit()
        db.refresh(note)
        return NoteOut(id=note.id, body=note.body)