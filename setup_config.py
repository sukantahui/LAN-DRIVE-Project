from getpass import getpass
from app import save_credentials

username = input("Create LAN Explorer username [lanuser]: ").strip() or "lanuser"
password = getpass("Create a strong password: ")
confirm = getpass("Confirm password: ")
if len(password) < 10:
    raise SystemExit("Use a password with at least 10 characters.")
if password != confirm:
    raise SystemExit("Passwords do not match.")

save_credentials(username, password)
print("config.json created. Keep it private; it contains your password hash, session secret, and drive rules.")
