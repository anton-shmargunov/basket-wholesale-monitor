"""Login against the app_users entries in Streamlit secrets."""

import hmac

import streamlit as st

from bskuw.passwords import normalize_username, verify_password


def is_logged_in():
    return bool(st.session_state.get("auth_name"))


def current_name():
    return st.session_state.get("auth_name") or ""


def log_out():
    st.session_state.pop("auth_name", None)


def require_login():
    """Stop a page that was opened without a signed-in name."""
    if is_logged_in():
        return
    st.title("Basket-Wholesale Monitor (BWM)")
    st.caption("v.1.0.2")
    st.caption("Tracking baskets, SKU attributes, and wholesale sales on this machine.")
    st.caption("On Data, download the database to keep a copy on your computer. Upload that file to open it again.")
    st.info("Sign in on Home to open this page.")
    st.stop()


def check_password(password, password_hash):
    """Return True when the password matches a pbkdf2_sha256 hash."""
    return verify_password(password, password_hash)


def authenticate(name, password):
    """Return the stored name when the password matches. Otherwise return None."""
    wanted = normalize_username(name)
    if not wanted or password is None or password == "":
        return None
    try:
        users = st.secrets["app_users"]
    except Exception:
        return None
    matched = None
    for key in users:
        entry = users[key]
        stored_name = str(entry.get("name", "")).strip()
        stored_hash = str(entry.get("password_hash", ""))
        login_names = [normalize_username(key)]
        if stored_name:
            login_names.append(normalize_username(stored_name))
        name_ok = any(_same_text(candidate, wanted) for candidate in login_names)
        password_ok = check_password(password, stored_hash)
        if name_ok and password_ok and matched is None:
            matched = stored_name or str(key)
    return matched


def _same_text(left, right):
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def login_form():
    """Name and password. The name field starts empty."""
    with st.form("login"):
        name = st.text_input("Name", value="")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")
    if not submitted:
        return
    signed_in = authenticate(name, password)
    if not signed_in:
        st.error("Name or password is incorrect.")
        return
    st.session_state["auth_name"] = signed_in
    st.rerun()
