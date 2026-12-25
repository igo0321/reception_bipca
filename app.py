"""
コンクールイベント 出場者受付システム（Google スプレッドシート版）
Version: 2.0.0
"""

import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timezone, timedelta
import time
import uuid
import re
import smtplib
from email.mime.text import MIMEText
from email.utils import formataddr

# ==============================================================================
# バージョン情報・定数定義
# ==============================================================================
APP_VERSION = "2.0.0"
JST = timezone(timedelta(hours=9))

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# シート定義（存在しない場合は起動時に自動生成されます）
SHEET_SCHEMAS = {
    "Venues": ["ID", "Name", "Message", "Order", "Active"],
    "Departments": ["ID", "Name", "Order", "Active"],
    "Form_Items": ["ID", "Label", "Type", "Options", "Condition", "Order", "Active"],
    "Staff": ["ID", "Name", "Email", "Assigned_Venue", "Created_At"],
    "Submissions": ["ID", "Timestamp", "Venue", "Department", "Name", "Phone", "Other"],
    "Config": ["Key", "Value"],
}

# ==============================================================================
# ページ初期設定
# ==============================================================================
st.set_page_config(page_title="受付システム", layout="wide")

st.markdown("""
<style>
    .stAppViewContainer { transition: none !important; }
    .element-container { transition: none !important; }
</style>
""", unsafe_allow_html=True)


# ==============================================================================
# 共通ヘルパー関数
# ==============================================================================
def now_jst_str() -> str:
    """現在の日本時間を文字列で返す"""
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")


def generate_id(prefix: str = "") -> str:
    """短い一意IDを生成する"""
    token = uuid.uuid4().hex[:8].upper()
    return f"{prefix}{token}" if prefix else token


def parse_bool(val, default: bool = True) -> bool:
    """スプレッドシート上の文字列・真偽値を柔軟にboolへ変換する"""
    if isinstance(val, bool):
        return val
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("true", "1", "yes", "on", "はい")


def parse_int(val, default: int = 999) -> int:
    """数値を安全にintへ変換する"""
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def split_comma_list(text: str) -> list[str]:
    """半角カンマ・全角読点の両方で分割してトリムする"""
    if not text:
        return []
    return [item.strip() for item in str(text).replace("、", ",").split(",") if item.strip()]


def with_retry(func, max_retries: int = 4, base_delay: float = 1.0):
    """Google Sheets APIの一時エラー（429/5xx等）に対する指数バックオフ付きリトライ"""
    last_exc = None
    for attempt in range(max_retries):
        try:
            return func()
        except gspread.exceptions.APIError as e:
            last_exc = e
            status_code = getattr(e.response, "status_code", None)
            if status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            raise
        except Exception as e:
            last_exc = e
            if attempt < max_retries - 1 and "Connection" in type(e).__name__:
                time.sleep(base_delay * (2 ** attempt))
                continue
            raise
    raise last_exc


# ==============================================================================
# Google スプレッドシート接続・シート初期化
# ==============================================================================
def _extract_spreadsheet_id(url_or_id: str) -> str:
    """URLまたはスプレッドシートIDからID部分を抽出する"""
    text = str(url_or_id).strip()
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", text)
    if match:
        return match.group(1)
    return text


@st.cache_resource(show_spinner=False)
def get_spreadsheet():
    """サービスアカウントでGoogleスプレッドシートに接続し、必須シートを初期化する"""
    if "gcp_service_account" not in st.secrets:
        raise KeyError("secrets.toml に [gcp_service_account] セクションが見つかりません。")
    if "gsheet" not in st.secrets:
        raise KeyError("secrets.toml に [gsheet] セクションが見つかりません。")

    gsheet_cfg = st.secrets["gsheet"]
    url_or_id = gsheet_cfg.get("spreadsheet_url") or gsheet_cfg.get("spreadsheet_id")
    if not url_or_id:
        raise KeyError("secrets.toml の [gsheet] に spreadsheet_url または spreadsheet_id を設定してください。")

    creds_info = dict(st.secrets["gcp_service_account"])
    # 改行エスケープが文字列のまま入っている場合の補正
    if "private_key" in creds_info and isinstance(creds_info["private_key"], str):
        creds_info["private_key"] = creds_info["private_key"].replace("\\n", "\n")

    creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    client = gspread.authorize(creds)

    spreadsheet_id = _extract_spreadsheet_id(url_or_id)
    sh = with_retry(lambda: client.open_by_key(spreadsheet_id))

    # 必須6シートの存在確認と自動生成
    existing_titles = {ws.title: ws for ws in with_retry(lambda: sh.worksheets())}
    for sheet_name, headers in SHEET_SCHEMAS.items():
        if sheet_name not in existing_titles:
            ws = with_retry(
                lambda sn=sheet_name, cols=len(headers): sh.add_worksheet(
                    title=sn, rows=1000, cols=max(cols, 10)
                )
            )
            with_retry(lambda w=ws, h=headers: w.update(values=[h], range_name="A1", value_input_option="RAW"))
        else:
            ws = existing_titles[sheet_name]
            first_row = with_retry(lambda w=ws: w.row_values(1))
            if not first_row or all(str(c).strip() == "" for c in first_row):
                with_retry(lambda w=ws, h=headers: w.update(values=[h], range_name="A1", value_input_option="RAW"))

    return sh


def get_worksheet(sheet_name: str):
    """指定名のワークシートを取得する"""
    sh = get_spreadsheet()
    try:
        return with_retry(lambda: sh.worksheet(sheet_name))
    except gspread.exceptions.WorksheetNotFound:
        headers = SHEET_SCHEMAS[sheet_name]
        ws = with_retry(lambda: sh.add_worksheet(title=sheet_name, rows=1000, cols=max(len(headers), 10)))
        with_retry(lambda: ws.update(values=[headers], range_name="A1", value_input_option="RAW"))
        return ws


def _read_sheet_as_dicts(sheet_name: str) -> list[dict]:
    """
    シート全行を1リクエストで安全に辞書リストへ変換する。
    空行・列数不足・余分な空列があってもクラッシュしない。
    各辞書には内部管理用の '_row_num' (1-indexed) を付与する。
    """
    ws = get_worksheet(sheet_name)
    all_values = with_retry(lambda: ws.get_all_values())
    if not all_values:
        return []

    raw_headers = [str(h).strip() for h in all_values[0]]
    expected_headers = SHEET_SCHEMAS[sheet_name]

    # ヘッダー行が空だった場合はスキーマを使用
    headers = raw_headers if any(raw_headers) else expected_headers

    records = []
    for row_idx, row in enumerate(all_values[1:], start=2):
        # 全列が空白の行はスキップ（Airtable移行時等でよく起きる空行エラーを防止）
        if not any(str(cell).strip() for cell in row):
            continue
        item = {"_row_num": row_idx}
        for col_idx, header in enumerate(headers):
            if not header:
                continue
            item[header] = row[col_idx] if col_idx < len(row) else ""
        # スキーマ上の不足キーを空文字で補完
        for key in expected_headers:
            item.setdefault(key, "")
        # ID列を持つシートで手動入力によりIDが空だった場合のフォールバック
        if "ID" in expected_headers and not str(item.get("ID", "")).strip():
            item["ID"] = f"ROW_{row_idx}"
        records.append(item)

    return records


def _overwrite_sheet(sheet_name: str, rows_as_dicts: list[dict]):
    """指定シートをヘッダー＋全データで一括上書きする（API呼び出し最小化）"""
    ws = get_worksheet(sheet_name)
    headers = SHEET_SCHEMAS[sheet_name]
    matrix = [headers]
    for r in rows_as_dicts:
        row_values = []
        for h in headers:
            val = r.get(h, "")
            if isinstance(val, bool):
                val = "True" if val else "False"
            elif val is None:
                val = ""
            row_values.append(str(val))
        matrix.append(row_values)

    with_retry(lambda: ws.clear())
    with_retry(lambda: ws.update(values=matrix, range_name="A1", value_input_option="RAW"))


def _append_row_dict(sheet_name: str, row_dict: dict):
    """指定シートの末尾に1行を安全に追記する（同時受付時の競合を回避）"""
    ws = get_worksheet(sheet_name)
    headers = SHEET_SCHEMAS[sheet_name]
    row_values = []
    for h in headers:
        val = row_dict.get(h, "")
        if isinstance(val, bool):
            val = "True" if val else "False"
        elif val is None:
            val = ""
        row_values.append(str(val))

    with_retry(lambda: ws.append_row(row_values, value_input_option="RAW"))


# ==============================================================================
# キャッシュ付きデータ取得関数
# ==============================================================================
@st.cache_data(ttl=300, show_spinner=False)
def get_config_dict() -> dict:
    """Configシートの全設定を辞書としてキャッシュ取得する"""
    rows = _read_sheet_as_dicts("Config")
    config = {}
    for r in rows:
        k = str(r.get("Key", "")).strip()
        if k:
            config[k] = str(r.get("Value", ""))
    return config


@st.cache_data(ttl=300, show_spinner=False)
def get_app_settings() -> dict:
    """アプリ全体の表示設定を一括取得する"""
    cfg = get_config_dict()
    return {
        "page_title": cfg.get("page_title") or "受付システム",
        "admin_email": cfg.get("admin_email", ""),
        "label_a": cfg.get("label_selector_a") or "参加会場",
        "vis_a": parse_bool(cfg.get("visible_selector_a", "True"), default=True),
        "label_b": cfg.get("label_selector_b") or "出場部門",
        "vis_b": parse_bool(cfg.get("visible_selector_b", "True"), default=True),
    }


@st.cache_data(ttl=300, show_spinner=False)
def get_selector_a_options() -> list[dict]:
    """セレクター①（参加会場）の全件を取得しOrder順にソート"""
    rows = _read_sheet_as_dicts("Venues")
    for r in rows:
        r["Order"] = parse_int(r.get("Order"), 999)
        r["Active"] = parse_bool(r.get("Active"), True)
    rows.sort(key=lambda x: x["Order"])
    return rows


@st.cache_data(ttl=300, show_spinner=False)
def get_selector_b_options() -> list[dict]:
    """セレクター②（出場部門）の有効項目を取得しOrder順にソート"""
    rows = _read_sheet_as_dicts("Departments")
    active_rows = []
    for r in rows:
        r["Order"] = parse_int(r.get("Order"), 999)
        r["Active"] = parse_bool(r.get("Active"), True)
        if r["Active"] and str(r.get("Name", "")).strip():
            active_rows.append(r)
    active_rows.sort(key=lambda x: x["Order"])
    return active_rows


@st.cache_data(ttl=300, show_spinner=False)
def get_form_items(active_only: bool = True) -> list[dict]:
    """追加質問項目を取得しOrder順にソート"""
    rows = _read_sheet_as_dicts("Form_Items")
    result = []
    for r in rows:
        r["Order"] = parse_int(r.get("Order"), 999)
        r["Active"] = parse_bool(r.get("Active"), True)
        if active_only and not r["Active"]:
            continue
        result.append(r)
    result.sort(key=lambda x: x["Order"])
    return result


@st.cache_data(ttl=120, show_spinner=False)
def get_all_staff() -> list[dict]:
    """登録済みスタッフ一覧を取得"""
    return _read_sheet_as_dicts("Staff")


@st.cache_data(ttl=60, show_spinner=False)
def get_all_submissions() -> list[dict]:
    """受付データ一覧を取得"""
    return _read_sheet_as_dicts("Submissions")


def clear_all_cache():
    """データキャッシュをすべてクリアする"""
    st.cache_data.clear()


# ==============================================================================
# データ更新・削除関数
# ==============================================================================
def get_password(key: str, fallback_default: str) -> str:
    """
    パスワードを Config -> secrets.toml([auth]) -> fallback_default の順で取得する
    """
    cfg = get_config_dict()
    val = cfg.get(key, "").strip()
    if val:
        return val
    if "auth" in st.secrets and key in st.secrets["auth"]:
        secret_val = str(st.secrets["auth"][key]).strip()
        if secret_val:
            return secret_val
    return fallback_default


def save_config_updates(updates: dict):
    """複数のConfig設定を1回のシート上書きで一括保存する"""
    current = get_config_dict().copy()
    for k, v in updates.items():
        if isinstance(v, bool):
            current[k] = "True" if v else "False"
        else:
            current[k] = str(v)

    rows = [{"Key": k, "Value": v} for k, v in current.items()]
    _overwrite_sheet("Config", rows)
    clear_all_cache()


def add_venue(name: str, message: str, order: int):
    _append_row_dict("Venues", {
        "ID": generate_id("V-"),
        "Name": name.strip(),
        "Message": message,
        "Order": int(order),
        "Active": True,
    })
    clear_all_cache()


def update_venue(target_id: str, name: str, message: str, order: int, active: bool):
    rows = get_selector_a_options()
    updated = []
    for r in rows:
        if r["ID"] == target_id:
            r = {
                "ID": r["ID"],
                "Name": name.strip(),
                "Message": message,
                "Order": int(order),
                "Active": bool(active),
            }
        updated.append(r)
    _overwrite_sheet("Venues", updated)
    clear_all_cache()


def delete_venue(target_id: str):
    rows = [r for r in get_selector_a_options() if r["ID"] != target_id]
    _overwrite_sheet("Venues", rows)
    clear_all_cache()


def replace_departments(names: list[str]):
    """セレクター②を一括置換（APIコールを大幅に削減）"""
    rows = [
        {"ID": generate_id("D-"), "Name": name, "Order": i + 1, "Active": True}
        for i, name in enumerate(names)
    ]
    _overwrite_sheet("Departments", rows)
    clear_all_cache()


def add_form_item(label: str, q_type: str, options: str, condition: str, order: int):
    _append_row_dict("Form_Items", {
        "ID": generate_id("Q-"),
        "Label": label.strip(),
        "Type": q_type,
        "Options": options.strip(),
        "Condition": condition.strip(),
        "Order": int(order),
        "Active": True,
    })
    clear_all_cache()


def update_form_item(target_id: str, label: str, q_type: str, options: str, condition: str, order: int, active: bool):
    rows = get_form_items(active_only=False)
    updated = []
    for r in rows:
        if r["ID"] == target_id:
            r = {
                "ID": r["ID"],
                "Label": label.strip(),
                "Type": q_type,
                "Options": options.strip(),
                "Condition": condition.strip(),
                "Order": int(order),
                "Active": bool(active),
            }
        updated.append(r)
    _overwrite_sheet("Form_Items", updated)
    clear_all_cache()


def delete_form_item(target_id: str):
    rows = [r for r in get_form_items(active_only=False) if r["ID"] != target_id]
    _overwrite_sheet("Form_Items", rows)
    clear_all_cache()


def add_staff(name: str, email: str, assigned_venue: str):
    _append_row_dict("Staff", {
        "ID": generate_id("S-"),
        "Name": name.strip(),
        "Email": email.strip(),
        "Assigned_Venue": assigned_venue,
        "Created_At": now_jst_str(),
    })
    clear_all_cache()


def delete_staff(target_id: str):
    rows = [r for r in get_all_staff() if r["ID"] != target_id]
    _overwrite_sheet("Staff", rows)
    clear_all_cache()


def add_submission(venue: str, department: str, name: str, phone: str, details_str: str) -> tuple[str, str]:
    """受付データを追記し、(受付ID, 受付日時) を返す"""
    ts = now_jst_str()
    sub_id = f"R-{datetime.now(JST).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    _append_row_dict("Submissions", {
        "ID": sub_id,
        "Timestamp": ts,
        "Venue": venue,
        "Department": department,
        "Name": name.strip(),
        "Phone": phone.strip(),
        "Other": details_str,
    })
    clear_all_cache()
    return sub_id, ts


def reset_event_data_only():
    """受付データとスタッフのみをクリア（会場・部門・質問・設定は保持）"""
    _overwrite_sheet("Submissions", [])
    _overwrite_sheet("Staff", [])
    clear_all_cache()


def reset_all_system(new_admin_pw: str, new_staff_pw: str):
    """全シートを完全初期化し、指定パスワードでConfigを再作成する"""
    for sheet_name in ("Submissions", "Staff", "Venues", "Departments", "Form_Items"):
        _overwrite_sheet(sheet_name, [])

    init_config = [
        {"Key": "admin_password", "Value": new_admin_pw},
        {"Key": "staff_password", "Value": new_staff_pw},
    ]
    _overwrite_sheet("Config", init_config)
    clear_all_cache()


# ==============================================================================
# メール送信関数
# ==============================================================================
def _send_smtp_email(from_name: str, to_addr: str, cc_addrs: list[str], subject: str, body: str) -> tuple[bool, str]:
    """SMTPでメールを送信し、(成否, エラー詳細) を返す"""
    try:
        smtp_server = st.secrets["mail"]["smtp_server"]
        smtp_port = int(st.secrets["mail"]["smtp_port"])
        sender_email = st.secrets["mail"]["sender_email"]
        sender_password = st.secrets["mail"]["sender_password"]
    except Exception:
        return False, "メールサーバー設定（secrets.toml の [mail]）が見つかりません。"

    cc_clean = [addr.strip() for addr in cc_addrs if addr and addr.strip() and addr.strip() != to_addr]
    recipients = list(dict.fromkeys([addr for addr in [to_addr] + cc_clean if addr]))
    if not recipients:
        return True, ""

    msg = MIMEText(body, _charset="utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, sender_email))
    msg["To"] = to_addr
    if cc_clean:
        msg["Cc"] = ", ".join(cc_clean)

    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=20) as server:
                server.login(sender_email, sender_password)
                server.send_message(msg, to_addrs=recipients)
        else:
            with smtplib.SMTP(smtp_server, smtp_port, timeout=20) as server:
                server.starttls()
                server.login(sender_email, sender_password)
                server.send_message(msg, to_addrs=recipients)
        return True, ""
    except Exception as e:
        return False, str(e)


def send_notification_email(settings, sub_id, timestamp, val_a, val_b, name, phone, details_text) -> tuple[bool, str]:
    """出場者受付時の通知メール（管理者＋担当スタッフ）"""
    admin_email = settings.get("admin_email", "").strip()
    if not admin_email and "mail" in st.secrets:
        admin_email = str(st.secrets["mail"].get("sender_email", "")).strip()

    staff_emails = []
    if val_a:
        staff_records = get_all_staff()
        staff_emails = [
            s["Email"].strip()
            for s in staff_records
            if s.get("Assigned_Venue") == val_a and s.get("Email", "").strip()
        ]

    subject_parts = [name]
    if val_a:
        subject_parts.append(val_a)
    if val_b:
        subject_parts.append(val_b)
    subject = f"【受付通知】 {' / '.join(subject_parts)}"

    body = f"""受付システムからの通知です。

■ 受付番号: {sub_id}
■ 受付日時: {timestamp}
■ {settings['label_a']}: {val_a if val_a else '(未設定)'}
■ {settings['label_b']}: {val_b if val_b else '(未設定)'}
■ 氏名: {name}
■ 電話番号: {phone}

--------------------------------------------------
【詳細回答】
{details_text if details_text else '(なし)'}
--------------------------------------------------
"""
    return _send_smtp_email(
        from_name=settings["page_title"],
        to_addr=admin_email,
        cc_addrs=staff_emails,
        subject=subject,
        body=body,
    )


def send_staff_registration_email(settings, s_name: str, s_email: str, venue: str) -> tuple[bool, str]:
    """スタッフ登録完了メール（本人To＋管理者Cc）"""
    admin_email = settings.get("admin_email", "").strip()
    if not admin_email and "mail" in st.secrets:
        admin_email = str(st.secrets["mail"].get("sender_email", "")).strip()

    body = (
        f"{s_name}様\n\n"
        f"{venue} ({settings['label_a']}) の担当として登録しました。\n\n"
        f"（※本メールは管理者 {admin_email} にも通知されています）"
    )
    return _send_smtp_email(
        from_name=settings["page_title"],
        to_addr=s_email,
        cc_addrs=[admin_email] if admin_email else [],
        subject="【システム通知】スタッフ登録完了",
        body=body,
    )


# ==============================================================================
# ページ1: 受付フォーム（出場者向け）
# ==============================================================================
def page_participant():
    settings = get_app_settings()
    st.header(settings["page_title"])

    st.session_state.setdefault("is_submitted", False)
    st.session_state.setdefault("submitted_msg", "")
    st.session_state.setdefault("submitted_id", "")
    st.session_state.setdefault("mail_warning", "")

    # --- 【完了画面】 ---
    if st.session_state.is_submitted:
        st.success(f"受付が完了しました（受付番号: {st.session_state.submitted_id}）")
        if st.session_state.mail_warning:
            st.warning(
                f"※受付データの記録は正常に完了しましたが、スタッフへの通知メール送信に失敗しました。"
                f"（詳細: {st.session_state.mail_warning}）"
            )

        st.markdown("---")
        st.subheader("📣 お知らせ")

        msg_display = st.session_state.submitted_msg.replace("\n", "  \n")
        if msg_display.strip():
            st.markdown(msg_display)
        else:
            st.info("受付が完了いたしました。")

        st.markdown("---")
        st.caption("※この画面を閉じてしまっても受付は完了しています。")

        if st.button("続けて別の出場者を受付する"):
            st.session_state.is_submitted = False
            st.session_state.submitted_msg = ""
            st.session_state.submitted_id = ""
            st.session_state.mail_warning = ""
            st.rerun()
        return

    # --- 【入力画面】 ---
    selected_val_a = None
    data_a = []
    if settings["vis_a"]:
        data_a = get_selector_a_options()
        active_opts_a = [v["Name"] for v in data_a if v["Active"] and v["Name"].strip()]
        if not active_opts_a:
            st.warning(f"現在受付可能な{settings['label_a']}はありません。")
            return
        selected_val_a = st.selectbox(settings["label_a"], active_opts_a)

    selected_val_b = None
    if settings["vis_b"]:
        data_b = get_selector_b_options()
        opts_b = [d["Name"] for d in data_b if d["Name"].strip()]
        if not opts_b:
            opts_b = ["設定なし"]
        selected_val_b = st.selectbox(settings["label_b"], opts_b)

    form_items = get_form_items(active_only=True)
    st.write("以下のフォームに入力し、受付を行ってください。")

    with st.form("reception_form"):
        name = st.text_input("氏名", placeholder="例：山田 太郎")
        phone = st.text_input("緊急連絡先（電話番号）", placeholder="例：090-0000-0000")

        visible_items = []
        for item in form_items:
            condition = item.get("Condition", "").strip()
            if condition:
                if not selected_val_b:
                    continue
                if selected_val_b not in split_comma_list(condition):
                    continue
            visible_items.append(item)

        custom_responses = {}
        if visible_items:
            st.markdown("---")
            st.subheader("詳細事項")
            for idx, item in enumerate(visible_items):
                label = item.get("Label") or "無題の質問"
                q_type = item.get("Type") or "text"
                options_str = item.get("Options", "")
                widget_key = f"q_{item.get('ID', idx)}"

                if q_type == "text":
                    custom_responses[label] = st.text_input(label, key=widget_key)
                elif q_type == "textarea":
                    custom_responses[label] = st.text_area(label, key=widget_key)
                elif q_type == "select":
                    opts = split_comma_list(options_str)
                    if not opts:
                        opts = ["（選択肢未設定）"]
                    custom_responses[label] = st.selectbox(label, opts, key=widget_key)
                elif q_type == "checkbox":
                    custom_responses[label] = st.checkbox(label, key=widget_key)

        other_info = st.text_area("その他・連絡事項")
        submitted = st.form_submit_button("受付を完了する", use_container_width=True, type="primary")

    if submitted:
        if not name.strip() or not phone.strip():
            st.error("「氏名」と「電話番号」は必須です。")
            return

        with st.spinner("受付データを送信しています。このままお待ちください..."):
            details_lines = []
            for label, answer in custom_responses.items():
                if isinstance(answer, bool):
                    answer = "はい" if answer else "いいえ"
                details_lines.append(f"【{label}】: {answer}")
            if other_info.strip():
                details_lines.append(f"\n【その他】: {other_info.strip()}")
            details_str = "\n".join(details_lines)

            try:
                sub_id, ts = add_submission(
                    venue=selected_val_a if selected_val_a else "(非表示)",
                    department=selected_val_b if selected_val_b else "(非表示)",
                    name=name,
                    phone=phone,
                    details_str=details_str,
                )
            except Exception as e:
                st.error(f"受付データの保存に失敗しました。時間をおいて再度お試しください。（詳細: {e}）")
                return

            mail_ok, mail_err = send_notification_email(
                settings, sub_id, ts, selected_val_a, selected_val_b, name.strip(), phone.strip(), details_str
            )

            msg_content = ""
            if selected_val_a:
                target = next((v for v in data_a if v["Name"] == selected_val_a), None)
                if target:
                    msg_content = target.get("Message", "")

            st.session_state.is_submitted = True
            st.session_state.submitted_msg = msg_content
            st.session_state.submitted_id = sub_id
            st.session_state.mail_warning = "" if mail_ok else mail_err
            st.rerun()


# ==============================================================================
# ページ2: スタッフ登録（運営向け）
# ==============================================================================
def page_staff_registration():
    settings = get_app_settings()
    st.header(f"スタッフ登録 ({settings['label_a']}担当)")

    st.session_state.setdefault("staff_auth_ok", False)

    if not st.session_state.staff_auth_ok:
        with st.form("staff_login_form"):
            staff_pass_input = st.text_input("スタッフ用パスワード", type="password")
            login_btn = st.form_submit_button("認証する")
        if login_btn:
            correct_staff_pass = get_password("staff_password", "staff123")
            if staff_pass_input == correct_staff_pass:
                st.session_state.staff_auth_ok = True
                st.rerun()
            else:
                st.error("パスワードが正しくありません。")
        return

    col_info, col_logout = st.columns([5, 1])
    col_info.success("スタッフ認証済み")
    if col_logout.button("ログアウト", key="staff_logout"):
        st.session_state.staff_auth_ok = False
        st.rerun()

    st.divider()

    data_a = get_selector_a_options()
    active_opts_a = [v["Name"] for v in data_a if v["Active"] and v["Name"].strip()]
    if not active_opts_a:
        st.warning(f"現在登録可能な{settings['label_a']}はありません。")
        return

    with st.form("staff_reg_form", clear_on_submit=True):
        venue = st.selectbox(f"担当する{settings['label_a']}", active_opts_a)
        s_name = st.text_input("スタッフ氏名")
        s_email = st.text_input("通知先メールアドレス")
        reg_submit = st.form_submit_button("登録する", type="primary")

    if reg_submit:
        if not s_name.strip() or not s_email.strip():
            st.error("氏名とメールアドレスを両方入力してください。")
            return
        if "@" not in s_email:
            st.error("メールアドレスの形式が正しくありません。")
            return

        with st.spinner("登録処理中..."):
            try:
                add_staff(s_name, s_email, venue)
            except Exception as e:
                st.error(f"スタッフ登録に失敗しました: {e}")
                return

            mail_ok, mail_err = send_staff_registration_email(settings, s_name.strip(), s_email.strip(), venue)
            if mail_ok:
                st.success(f"{s_name.strip()} 様を登録し、完了メールを送信しました。")
            else:
                st.warning(f"スタッフ登録は完了しましたが、メール送信に失敗しました: {mail_err}")


# ==============================================================================
# ページ3: 管理画面
# ==============================================================================
def page_admin():
    st.header("⚙️ 管理画面")

    st.session_state.setdefault("admin_auth_ok", False)

    if not st.session_state.admin_auth_ok:
        with st.form("admin_login_form"):
            password_input = st.text_input("管理者パスワード", type="password")
            login_btn = st.form_submit_button("ログイン")
        if login_btn:
            stored_pass = get_password("admin_password", "admin")
            if password_input == stored_pass:
                st.session_state.admin_auth_ok = True
                st.rerun()
            else:
                st.error("管理者パスワードが正しくありません。")
        return

    top_c1, top_c2, top_c3 = st.columns([4, 2, 1])
    top_c1.success("管理者ログイン中")
    if top_c2.button("🔄 シートから最新読込", use_container_width=True):
        clear_all_cache()
        st.rerun()
    if top_c3.button("ログアウト", key="admin_logout", use_container_width=True):
        st.session_state.admin_auth_ok = False
        st.rerun()

    settings = get_app_settings()
    label_a = settings["label_a"]
    label_b = settings["label_b"]

    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
        f"{label_a}設定",
        f"{label_b}設定",
        "入力項目",
        "スタッフ",
        "データ",
        "全体設定",
    ])

    # ------------------------------------------------------------------
    # Tab 1: セレクター①設定
    # ------------------------------------------------------------------
    with tab1:
        st.subheader(f"{label_a} の管理 (通知連携あり)")
        with st.expander("➕ 新規追加"):
            with st.form("add_a", clear_on_submit=True):
                v_name = st.text_input("名称")
                v_msg = st.text_area("完了時メッセージ")
                v_order = st.number_input("表示順", value=1, step=1)
                if st.form_submit_button("追加", type="primary"):
                    if v_name.strip():
                        with st.spinner("追加中..."):
                            add_venue(v_name, v_msg, int(v_order))
                        st.success("追加しました。")
                        st.rerun()
                    else:
                        st.error("名称を入力してください。")

        st.divider()
        data_a = get_selector_a_options()
        if not data_a:
            st.info(f"登録されている{label_a}はありません。")
        for v in data_a:
            title = f"#{v['Order']} {v['Name']}"
            if not v["Active"]:
                title += " 【非公開】"
            with st.expander(title, expanded=False):
                with st.form(f"edit_a_{v['ID']}"):
                    new_name = st.text_input("名称", value=v["Name"])
                    new_msg = st.text_area("完了時メッセージ", value=v.get("Message", ""), height=100)
                    new_order = st.number_input("表示順", value=int(v["Order"]), step=1)
                    is_active = st.checkbox("有効", value=bool(v["Active"]))

                    c1, c2 = st.columns(2)
                    save_clicked = c1.form_submit_button("更新", use_container_width=True)
                    del_clicked = c2.form_submit_button("削除", type="primary", use_container_width=True)

                    if save_clicked:
                        if new_name.strip():
                            with st.spinner("更新中..."):
                                update_venue(v["ID"], new_name, new_msg, int(new_order), is_active)
                            st.success("更新しました。")
                            st.rerun()
                        else:
                            st.error("名称は空にできません。")
                    if del_clicked:
                        with st.spinner("削除中..."):
                            delete_venue(v["ID"])
                        st.rerun()

    # ------------------------------------------------------------------
    # Tab 2: セレクター②設定（一括編集）
    # ------------------------------------------------------------------
    with tab2:
        st.subheader(f"{label_b} の管理 (データ・条件分岐用)")
        st.info("※テキストエリアで1行1項目として一括編集・並び替えができます。上から順に表示されます。")

        current_data = get_selector_b_options()
        current_names = [d["Name"] for d in current_data if d["Name"].strip()]
        default_text = "\n".join(current_names)

        with st.form("batch_edit_b"):
            updated_text = st.text_area(
                "項目一覧（1行1項目）",
                value=default_text,
                height=300,
                help="項目を追加、削除、並び替えする場合はここで編集して保存してください。",
            )
            if st.form_submit_button("保存して更新する", type="primary"):
                new_names = [line.strip() for line in updated_text.split("\n") if line.strip()]
                with st.spinner("一括更新中..."):
                    replace_departments(new_names)
                st.success(f"{len(new_names)}件の項目を更新しました。")
                st.rerun()

    # ------------------------------------------------------------------
    # Tab 3: 追加質問項目（追加・編集・削除対応）
    # ------------------------------------------------------------------
    with tab3:
        st.subheader("追加質問項目")
        q_types = ["text", "textarea", "select", "checkbox"]

        with st.expander("➕ 新規追加"):
            with st.form("add_item", clear_on_submit=True):
                i_label = st.text_input("質問ラベル")
                i_type = st.selectbox("タイプ", q_types)
                i_options = st.text_input("選択肢（select用：カンマまたは読点区切り）")
                i_cond = st.text_input(f"表示条件（{label_b}名：複数の場合はカンマ/読点区切り、空欄で常時表示）")
                i_order = st.number_input("順序", value=1, step=1)
                if st.form_submit_button("追加", type="primary"):
                    if i_label.strip():
                        with st.spinner("追加中..."):
                            add_form_item(i_label, i_type, i_options, i_cond, int(i_order))
                        st.success("追加しました。")
                        st.rerun()
                    else:
                        st.error("質問ラベルを入力してください。")

        st.divider()
        items = get_form_items(active_only=False)
        if not items:
            st.info("登録されている追加質問はありません。")
        for item in items:
            cond_str = f" (条件: {item['Condition']})" if item.get("Condition") else ""
            status_str = "" if item["Active"] else " 【非公開】"
            header_title = f"#{item['Order']} {item['Label']} [{item['Type']}]{cond_str}{status_str}"
            with st.expander(header_title, expanded=False):
                with st.form(f"edit_item_{item['ID']}"):
                    e_label = st.text_input("質問ラベル", value=item["Label"])
                    cur_type_idx = q_types.index(item["Type"]) if item["Type"] in q_types else 0
                    e_type = st.selectbox("タイプ", q_types, index=cur_type_idx)
                    e_options = st.text_input("選択肢（select用）", value=item.get("Options", ""))
                    e_cond = st.text_input(f"表示条件（{label_b}名）", value=item.get("Condition", ""))
                    e_order = st.number_input("順序", value=int(item["Order"]), step=1)
                    e_active = st.checkbox("有効", value=bool(item["Active"]))

                    c1, c2 = st.columns(2)
                    if c1.form_submit_button("更新", use_container_width=True):
                        if e_label.strip():
                            with st.spinner("更新中..."):
                                update_form_item(
                                    item["ID"], e_label, e_type, e_options, e_cond, int(e_order), e_active
                                )
                            st.success("更新しました。")
                            st.rerun()
                        else:
                            st.error("質問ラベルは空にできません。")
                    if c2.form_submit_button("削除", type="primary", use_container_width=True):
                        with st.spinner("削除中..."):
                            delete_form_item(item["ID"])
                        st.rerun()

    # ------------------------------------------------------------------
    # Tab 4: スタッフ管理
    # ------------------------------------------------------------------
    with tab4:
        st.subheader("スタッフ管理")
        st.caption(f"各スタッフの紐づき状況: {label_a}")

        staffs = get_all_staff()
        if not staffs:
            st.info("登録されているスタッフはいません。")
        else:
            h1, h2, h3, h4, h5 = st.columns([2, 2, 3, 2, 1])
            h1.markdown(f"**担当{label_a}**")
            h2.markdown("**氏名**")
            h3.markdown("**メール**")
            h4.markdown("**登録日時**")
            h5.markdown("**操作**")

            for s in staffs:
                c1, c2, c3, c4, c5 = st.columns([2, 2, 3, 2, 1])
                c1.write(s.get("Assigned_Venue") or "(未設定)")
                c2.write(s.get("Name", ""))
                c3.write(s.get("Email", ""))
                c4.write(s.get("Created_At", "-"))
                if c5.button("削除", key=f"del_staff_{s['ID']}"):
                    with st.spinner("削除中..."):
                        delete_staff(s["ID"])
                    st.rerun()

    # ------------------------------------------------------------------
    # Tab 5: データ管理（一覧プレビュー・フィルタ・CSVダウンロード）
    # ------------------------------------------------------------------
    with tab5:
        st.subheader("受付データ管理")
        subs = get_all_submissions()

        if not subs:
            st.info("まだ受付データはありません。")
        else:
            display_cols = ["ID", "Timestamp", "Venue", "Department", "Name", "Phone", "Other"]
            df = pd.DataFrame([{col: s.get(col, "") for col in display_cols} for s in subs])

            # フィルタUI
            f1, f2, f3 = st.columns(3)
            venue_opts = ["すべて"] + sorted([v for v in df["Venue"].unique() if v])
            dept_opts = ["すべて"] + sorted([d for d in df["Department"].unique() if d])
            filter_v = f1.selectbox(f"{label_a}で絞り込み", venue_opts)
            filter_d = f2.selectbox(f"{label_b}で絞り込み", dept_opts)
            search_kw = f3.text_input("氏名・電話番号で検索", placeholder="キーワード入力")

            filtered_df = df.copy()
            if filter_v != "すべて":
                filtered_df = filtered_df[filtered_df["Venue"] == filter_v]
            if filter_d != "すべて":
                filtered_df = filtered_df[filtered_df["Department"] == filter_d]
            if search_kw.strip():
                kw = search_kw.strip()
                filtered_df = filtered_df[
                    filtered_df["Name"].str.contains(kw, case=False, na=False)
                    | filtered_df["Phone"].str.contains(kw, case=False, na=False)
                ]

            st.write(f"表示件数: **{len(filtered_df)}件** / 全 **{len(df)}件**")
            st.dataframe(filtered_df, use_container_width=True, hide_index=True)

            dl_c1, dl_c2 = st.columns(2)
            ts_tag = datetime.now(JST).strftime("%Y%m%d_%H%M")
            csv_filtered = filtered_df.to_csv(index=False).encode("utf-8-sig")
            dl_c1.download_button(
                "📥 絞り込み結果をCSVダウンロード (Excel対応)",
                csv_filtered,
                f"submissions_filtered_{ts_tag}.csv",
                "text/csv",
                use_container_width=True,
            )
            csv_all = df.to_csv(index=False).encode("utf-8-sig")
            dl_c2.download_button(
                "📥 全件をCSVダウンロード (Excel対応)",
                csv_all,
                f"submissions_all_{ts_tag}.csv",
                "text/csv",
                use_container_width=True,
            )

    # ------------------------------------------------------------------
    # Tab 6: 全体設定 & 2段階リセット
    # ------------------------------------------------------------------
    with tab6:
        st.subheader("全体設定・名称変更")
        with st.form("global_config"):
            st.markdown("##### 🏷️ 表示名と表示ON/OFF")
            col_a1, col_a2 = st.columns([3, 1])
            new_label_a = col_a1.text_input("セレクター①の名称（メール紐づけあり）", value=settings["label_a"])
            new_vis_a = col_a2.checkbox("①を表示する", value=settings["vis_a"])

            col_b1, col_b2 = st.columns([3, 1])
            new_label_b = col_b1.text_input("セレクター②の名称（データのみ）", value=settings["label_b"])
            new_vis_b = col_b2.checkbox("②を表示する", value=settings["vis_b"])

            st.divider()
            st.markdown("##### 🔐 認証・その他")
            new_title = st.text_input("画面タイトル", value=settings["page_title"])
            new_email = st.text_input(
                "管理者メールアドレス（通知先）",
                value=settings["admin_email"],
                placeholder="未設定時は送信元メールアドレスが使用されます",
            )
            new_pass = st.text_input("新しい管理者パスワード（変更しない場合は空欄）", type="password")
            new_staff_pass = st.text_input("新しいスタッフ登録パスワード（変更しない場合は空欄）", type="password")

            if st.form_submit_button("全設定を保存", type="primary"):
                updates = {
                    "label_selector_a": new_label_a.strip() or "参加会場",
                    "visible_selector_a": new_vis_a,
                    "label_selector_b": new_label_b.strip() or "出場部門",
                    "visible_selector_b": new_vis_b,
                    "page_title": new_title.strip() or "受付システム",
                    "admin_email": new_email.strip(),
                }
                if new_pass.strip():
                    updates["admin_password"] = new_pass.strip()
                if new_staff_pass.strip():
                    updates["staff_password"] = new_staff_pass.strip()

                with st.spinner("設定を保存中..."):
                    save_config_updates(updates)
                st.success("設定を更新しました。")
                st.rerun()

        # --- 2段階システム初期化セクション ---
        st.divider()
        st.markdown("### ⚠️ システム初期化・リセット")

        with st.expander("🧹 パターン①：受付データ・スタッフのみリセット（次回大会向け）"):
            st.info(
                "出場者の受付データ（Submissions）と登録スタッフ（Staff）のみを削除します。\n"
                "会場・部門・質問項目・画面タイトル・パスワードなどの設定はすべて残ります。"
            )
            confirm_partial = st.checkbox("受付データとスタッフ情報を削除することを承認します")
            if confirm_partial:
                if st.button("受付・スタッフデータのみ削除を実行", type="primary"):
                    with st.spinner("データを削除中..."):
                        reset_event_data_only()
                    st.success("受付データとスタッフ情報をリセットしました（各種設定は保持されています）。")

        with st.expander("💥 パターン②：完全初期化（全データ・全設定を消去）"):
            st.warning(
                "【注意】この操作を行うと、受付データ・スタッフ・会場・部門・質問項目・画面設定の"
                "**すべてのシート内容が完全に削除**され、初期状態に戻ります。"
            )
            reset_admin_pw = st.text_input("初期化後の管理者パスワード（必須）", type="password", key="reset_admin_pw")
            reset_staff_pw = st.text_input("初期化後のスタッフパスワード（必須）", type="password", key="reset_staff_pw")
            confirm_full = st.checkbox("すべてのデータと設定を削除し、完全初期化することを承認します")
            if confirm_full:
                if st.button("完全初期化を実行する", type="primary"):
                    if not reset_admin_pw.strip() or not reset_staff_pw.strip():
                        st.error("初期化後の管理者パスワードとスタッフパスワードを両方入力してください。")
                    else:
                        with st.spinner("全データを削除・初期化中..."):
                            reset_all_system(reset_admin_pw.strip(), reset_staff_pw.strip())
                        st.session_state.admin_auth_ok = False
                        st.success("システムを完全に初期化しました。新しく設定したパスワードで再ログインしてください。")


# ==============================================================================
# メインエントリーポイント
# ==============================================================================
def main():
    # 初回接続と必須シート初期化の確認
    try:
        get_spreadsheet()
    except Exception as e:
        st.error(
            "Google スプレッドシートへの接続に失敗しました。\n\n"
            "以下の設定をご確認ください：\n"
            "1. `.streamlit/secrets.toml`（またはStreamlit CloudのSecrets）に `[gcp_service_account]` と `[gsheet]` が正しく設定されているか\n"
            "2. 対象のスプレッドシートがサービスアカウントのメールアドレスに「編集者」として共有されているか\n"
            "3. Google Cloud で「Google Sheets API」と「Google Drive API」が有効化されているか\n\n"
            f"**エラー詳細:** `{e}`"
        )
        st.stop()

    st.sidebar.title("メニュー")
    page = st.sidebar.radio("移動先", ["受付フォーム", "スタッフ登録", "管理者ログイン"])
    st.sidebar.divider()
    st.sidebar.caption(f"System Version: v{APP_VERSION}")

    if page == "受付フォーム":
        page_participant()
    elif page == "スタッフ登録":
        page_staff_registration()
    elif page == "管理者ログイン":
        page_admin()


if __name__ == "__main__":
    main()
