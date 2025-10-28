from flask import Flask, render_template, request, session
import os
import pandas as pd
import tempfile
import socket
import paramiko
import winrm  

app = Flask(__name__)
app.secret_key = 'your-secret-key-change-this'  

# Temporary folder for uploaded files
UPLOAD_FOLDER = tempfile.gettempdir()
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER


def detect_os(ip, username, password):
    """Detect if remote system is Linux or Windows."""
    # Try Linux first
    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(ip, username=username, password=password, timeout=5)
        stdin, stdout, stderr = client.exec_command("uname")
        result = stdout.read().decode().strip().lower()
        client.close()
        if result:
            return "linux"
    except paramiko.AuthenticationException:
        # Authentication failed, but it’s Linux
        return "linux"
    except paramiko.ssh_exception.NoValidConnectionsError:
        # SSH port unreachable → maybe Windows
        pass
    except Exception:
        return None   # don’t force WinRM if it looks like Linux

    # Try Windows only if SSH is unreachable
    try:
        session = winrm.Session(f"http://{ip}:5985/wsman", auth=(username, password), transport="ntlm")
        result = session.run_cmd("ver")
        if result.status_code == 0:
            return "windows"
    except Exception:
        pass

    return None


def run_remote_command(ip, username, password, command, os_type=None):
    """ Connect to remote server (Linux SSH / Windows WinRM) and execute command. """
    output, error, exit_status = "", "", -1

    if not ip:
        return None, "IP is missing", exit_status
    if not username or not password:
        return None, "Please check username or password", exit_status

    if not os_type:
        os_type = detect_os(ip, username, password)
        if not os_type:
            return None, "OS_DETECTION_FAILED", 1

    try:
        if os_type == "linux":
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(ip, username=username, password=password, timeout=10)
            stdin, stdout, stderr = client.exec_command(command)
            output = stdout.read().decode().strip()
            error = stderr.read().decode().strip()
            exit_status = stdout.channel.recv_exit_status()
            client.close()

        elif os_type == "windows":
            session = winrm.Session(f"http://{ip}:5985/wsman", auth=(username, password), transport="ntlm")
            result = session.run_cmd(command)
            output = result.std_out.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\x00", "").strip()
            error = result.std_err.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\x00", "").strip()

            exit_status = result.status_code

        if "command not found" in error.lower():
            return "", f"Invalid command: {command.split()[0]}", exit_status
        if exit_status != 0 and error:
            return output, f"Invalid parameter or argument: {error}", exit_status

    except paramiko.AuthenticationException:
        return None, "AUTH_ERROR", 1
    except (paramiko.ssh_exception.NoValidConnectionsError, socket.gaierror, TimeoutError):
        return None, "IP_ERROR", 1
    except Exception as e:
        return None, str(e), -1

    return output, error, exit_status


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        action = request.form.get("action")  
        # ip = request.form.get("ip")          
        # username = request.form.get("username") 
        # password = request.form.get("password")  

        # os_type = detect_os(ip, username, password)
        # if not os_type:
        #     return render_template("index.html", auth_error="OS detection failed")

        if action == "execute":
            os_type = session.get('os_type')
            ip = session.get('ip')
            username = session.get('username')
            password = session.get('password')

        else: 
            ip = request.form.get("ip")
            username = request.form.get("username")
            password = request.form.get("password")
            os_type = detect_os(ip, username, password)
            if not os_type:
                return render_template("index.html", auth_error="OS detection failed")

        #Always refresh session values
        session['os_type'] = os_type
        session['ip'] = ip        
        session['username'] = username
        session['password'] = password

        _, auth_error, _ = run_remote_command(ip, username, password, "echo credentials checked", os_type)
        if auth_error == "AUTH_ERROR":
            return render_template("index.html", auth_error="Invalid username or password")
        if auth_error == "IP_ERROR":
            return render_template("index.html", auth_error="Target IP/host is unreachable")

        
        if action == "execute" and 'commands' in session:
            commands_data = session['commands']
            results = []
            for cmd_data in commands_data:
                output, error, exit_status = run_remote_command(
                    session.get('ip'),
                    session.get('username'),
                    session.get('password'),
                    cmd_data['command'],
                    os_type
                ) 
                results.append({
                    "sheet": cmd_data.get("sheet", "Unknown"),
                    "description": cmd_data["description"],
                    "command": cmd_data["command"],
                    "output": output,
                    "error": error,
                    "exit_status": exit_status
                })
            return render_template("results.html", results=results,
                                   all_ok=False, only_cmd_not_found=False, show_error=False, exit_status=exit_status)

        # Handle file upload
        if 'file' not in request.files:
            return "No file uploaded", 400
        file = request.files['file']
        if file.filename == "":
            return "No file selected", 400

        filepath = os.path.join(app.config['UPLOAD_FOLDER'], file.filename)
        file.save(filepath)

        # Read CSV or Excel
        ext = file.filename.split(".")[-1].lower()
        if ext == "csv":
            df = pd.read_csv(filepath)
            sheet_dfs = {"Sheet1": df} 
        elif ext in ["xlsx", "xls"]:
            all_sheets = pd.read_excel(filepath, sheet_name=None)
            sheet_dfs = {name: df for name, df in all_sheets.items() if "Command" in name}
            if not sheet_dfs:
                return render_template("index.html", auth_error="No sheet with 'Command' found in file")
        else:
            return render_template("index.html", auth_error="Unsupported file type")

        results = []
        all_ok = True
        only_cmd_not_found = True
        commands_data = []  

        for sheet_name, df in sheet_dfs.items():
            if "Description" not in df.columns or "Command" not in df.columns:
                return render_template("index.html", auth_error=f"sheet '{sheet_name}' must have 'Description' and 'Command' columns")

            for _, row in df.iterrows():
                description = str(row["Description"])
                command = str(row["Command"])
                output, error, exit_status = "", "", None

                commands_data.append({
                    "sheet": sheet_name,
                    "description": description,
                    "command": command,
                    "exit_status": exit_status
                })

                if action == "check":
                    if os_type == "linux":
                        test_cmd = f"which {command.split()[0]}"
                    else:
                        test_cmd = f"where {command.split()[0]}"

                    test_output, test_error, exit_status = run_remote_command(ip, username, password, test_cmd, os_type)
                    if test_error or not test_output:
                        error = "Command not found"
                        all_ok = False
                    else:
                        output = "Command exists"

                results.append({
                    "sheet": sheet_name,
                    "description": description,
                    "command": command,
                    "output": output,
                    "error": error,
                    "exit_status": exit_status
                })

        # Save session info
        session['commands'] = commands_data
        session['os_type'] = os_type 
        session['ip'] = ip        
        session['username'] = username
        session['password'] = password

        return render_template("results.html", results=results,
                               all_ok=all_ok, only_cmd_not_found=only_cmd_not_found, show_error=True, exit_status=exit_status)

    return render_template("index.html")


def find_free_port(start_port=5000, max_port=9000):
    """Find a free port on localhost starting from start_port."""
    for port in range(start_port, max_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free ports available")


if __name__ == "__main__":
    import sys

    port = 5000
    if len(sys.argv) > 1:
        for i, arg in enumerate(sys.argv):
            if arg.startswith("--port="):
                port = int(arg.split("=")[1])
            elif arg == "--port" and i + 1 < len(sys.argv):
                port = int(sys.argv[i + 1])

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("0.0.0.0", port))
    except OSError:
        old_port = port
        port = find_free_port()
        print(f"Port {old_port} is in use. Using free port {port} instead.")

    app.run(host="0.0.0.0", port=port, debug=False)
