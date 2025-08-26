import os, io, csv
from datetime import date
from collections import defaultdict, OrderedDict

from flask import Flask, request, jsonify, send_file, send_from_directory, abort
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import create_engine, Integer, String, Float, ForeignKey, Date
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker, scoped_session

# ---------- 基础 ----------
app = Flask(__name__, static_folder="static")
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")

DB_URL = "sqlite:///app.db"
engine = create_engine(DB_URL, echo=False, future=True)

class Base(DeclarativeBase): ...
SessionLocal = scoped_session(sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False))

# ---------- 模型 ----------
class User(Base, UserMixin):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    transactions: Mapped[list["Transaction"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    def set_password(self, pwd: str): self.password_hash = generate_password_hash(pwd)
    def check_password(self, pwd: str) -> bool: return check_password_hash(self.password_hash, pwd)

class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    tx_date: Mapped[date] = mapped_column(Date, default=date.today)
    category: Mapped[str] = mapped_column(String(64), default="其他")
    description: Mapped[str] = mapped_column(String(255), default="")
    amount: Mapped[float] = mapped_column(Float)  # 正=收入 负=支出
    user: Mapped[User] = relationship(back_populates="transactions")

Base.metadata.create_all(engine)

# ---------- 登录 ----------
login_manager = LoginManager(app)
login_manager.login_view = "login"
@login_manager.user_loader
def load_user(user_id):
    db = SessionLocal()
    try:
        return db.get(User, int(user_id))
    finally:
        db.close()

# ---------- 工具 ----------
def ensure_owner(t: Transaction) -> bool:
    return t and t.user_id == current_user.id

def month_key(d: date) -> str:
    return d.strftime("%Y-%m")

def aggregate_monthly(txs):
    agg = defaultdict(float)
    for t in txs:
        agg[month_key(t.tx_date)] += t.amount
    return OrderedDict(sorted(agg.items(), key=lambda x: x[0]))

def aggregate_category_for_month(txs, ym: str):
    agg = defaultdict(float)
    for t in txs:
        if month_key(t.tx_date) == ym:
            agg[t.category or "其他"] += t.amount
    items = [(k, v) for k, v in agg.items() if abs(v) > 1e-12]
    items.sort(key=lambda kv: -abs(kv[1]))
    labels = [k for k, _ in items]
    values = [round(v, 2) for _, v in items]
    return labels, values

# ---------- 静态首页 ----------
@app.route("/")
def index_html():
    # 直接返回前端单页
    return send_from_directory(app.static_folder, "index.html")

# ---------- Auth APIs ----------
@app.post("/api/register")
def api_register():
    data = request.get_json(force=True)
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return ("用户名/密码不能为空", 400)
    db = SessionLocal()
    try:
        if db.query(User).filter_by(username=username).first():
            return ("用户名已存在", 400)
        u = User(username=username); u.set_password(password)
        db.add(u); db.commit()
        return ("OK", 200)
    finally:
        db.close()

@app.post("/api/login")
def api_login():
    data = request.get_json(force=True)
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    db = SessionLocal()
    try:
        u = db.query(User).filter_by(username=username).first()
        if u and u.check_password(password):
            login_user(u)  # 设置会话 Cookie
            return ("OK", 200)
        return ("用户名或密码错误", 401)
    finally:
        db.close()

@app.post("/api/logout")
@login_required
def api_logout():
    logout_user()
    return ("OK", 200)

@app.get("/api/me")
def api_me():
    if not current_user.is_authenticated:
        return ("", 401)
    return jsonify({"id": current_user.id, "username": current_user.username})

# ---------- 交易 CRUD ----------
@app.get("/api/transactions")
@login_required
def api_list_tx():
    db = SessionLocal()
    try:
        txs = (
            db.query(Transaction)
            .filter(Transaction.user_id == current_user.id)
            .order_by(Transaction.tx_date.desc(), Transaction.id.desc())
            .all()
        )
        return jsonify([
            {
                "id": t.id,
                "tx_date": t.tx_date.isoformat(),
                "category": t.category,
                "description": t.description,
                "amount": float(t.amount),
            } for t in txs
        ])
    finally:
        db.close()

@app.post("/api/transactions")
@login_required
def api_add_tx():
    data = request.get_json(force=True)
    db = SessionLocal()
    try:
        t = Transaction(
            user_id=current_user.id,
            tx_date=date.fromisoformat(data.get("tx_date") or date.today().isoformat()),
            category=(data.get("category") or "其他").strip(),
            description=(data.get("description") or "").strip(),
            amount=float(data.get("amount") or 0),
        )
        db.add(t); db.commit()
        return jsonify({"id": t.id}), 201
    except Exception as e:
        db.rollback(); return (str(e), 400)
    finally:
        db.close()

@app.put("/api/transactions/<int:tx_id>")
@login_required
def api_edit_tx(tx_id):
    data = request.get_json(force=True)
    db = SessionLocal()
    try:
        t = db.get(Transaction, tx_id)
        if not ensure_owner(t): return ("not found", 404)
        t.tx_date = date.fromisoformat(data.get("tx_date") or date.today().isoformat())
        t.category = (data.get("category") or "其他").strip()
        t.description = (data.get("description") or "").strip()
        t.amount = float(data.get("amount") or 0)
        db.commit()
        return ("OK", 200)
    except Exception as e:
        db.rollback(); return (str(e), 400)
    finally:
        db.close()

@app.delete("/api/transactions/<int:tx_id>")
@login_required
def api_delete_tx(tx_id):
    db = SessionLocal()
    try:
        t = db.get(Transaction, tx_id)
        if not ensure_owner(t): return ("not found", 404)
        db.delete(t); db.commit()
        return ("OK", 200)
    finally:
        db.close()

# ---------- 统计 ----------
@app.get("/api/stats/monthly")
@login_required
def api_stats_monthly():
    db = SessionLocal()
    try:
        txs = db.query(Transaction).filter(Transaction.user_id == current_user.id).all()
        month_agg = aggregate_monthly(txs)
        months = list(month_agg.keys())
        totals = [round(v, 2) for v in month_agg.values()]
        return jsonify({"months": months, "totals": totals})
    finally:
        db.close()

@app.get("/api/stats/category")
@login_required
def api_stats_category():
    ym = request.args.get("month")
    if not ym: return ("month required", 400)
    db = SessionLocal()
    try:
        txs = db.query(Transaction).filter(Transaction.user_id == current_user.id).all()
        labels, values = aggregate_category_for_month(txs, ym)
        return jsonify({"labels": labels, "values": values})
    finally:
        db.close()

# ---------- 导入导出 ----------
@app.get("/api/export")
@login_required
def api_export():
    db = SessionLocal()
    try:
        txs = (
            db.query(Transaction)
            .filter(Transaction.user_id == current_user.id)
            .order_by(Transaction.tx_date.asc(), Transaction.id.asc())
            .all()
        )
        output = io.StringIO()
        w = csv.writer(output)
        w.writerow(["id","tx_date","category","description","amount"])
        for t in txs:
            w.writerow([t.id, t.tx_date.isoformat(), t.category, t.description, f"{t.amount:.2f}"])
        mem = io.BytesIO(output.getvalue().encode("utf-8"))
        return send_file(mem, as_attachment=True, download_name=f"transactions_{current_user.username}.csv", mimetype="text/csv")
    finally:
        db.close()

@app.post("/api/import")
@login_required
def api_import():
    file = request.files.get("file")
    if not file: return ("file required", 400)
    try:
        content = file.stream.read().decode("utf-8", errors="ignore")
        reader = csv.DictReader(io.StringIO(content))
        required = {"tx_date","category","description","amount"}
        if not required.issubset({(c or '').strip() for c in (reader.fieldnames or [])}):
            return ("缺少必要列: tx_date, category, description, amount", 400)
        db = SessionLocal()
        imported = 0
        for row in reader:
            try:
                t = Transaction(
                    user_id=current_user.id,
                    tx_date=date.fromisoformat((row.get("tx_date") or "").strip()),
                    category=(row.get("category") or "其他").strip(),
                    description=(row.get("description") or "").strip(),
                    amount=float((row.get("amount") or "0").strip())
                )
                db.add(t); imported += 1
            except Exception:
                continue
        db.commit(); db.close()
        return (f"imported {imported}", 200)
    except Exception as e:
        return (str(e), 400)

# ---------- 启动 ----------
if __name__ == "__main__":
    # 确保 static/index.html 存在，否则给个提示
    if not os.path.exists(os.path.join(app.static_folder, "index.html")):
        os.makedirs(app.static_folder, exist_ok=True)
        with open(os.path.join(app.static_folder, "index.html"), "w", encoding="utf-8") as f:
            f.write("<h1>请将前端 index.html 放到 static/ 目录</h1>")
    app.run(debug=True)
