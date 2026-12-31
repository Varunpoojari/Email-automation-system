from flask import Flask, render_template, request, jsonify
from urllib.parse import urlsplit
import smtplib
import ssl
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.utils import formataddr, getaddresses
import hashlib
import os
from dotenv import load_dotenv
import json
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

app = Flask(__name__)
load_dotenv()

# Configuration
UPLOAD_FOLDER = 'uploads'
TEMPLATE_FOLDER = 'templates/email_templates'
ALLOWED_EXTENSIONS = {'txt', 'pdf', 'doc', 'docx', 'xls', 'xlsx', 'jpg', 'png'}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(TEMPLATE_FOLDER, exist_ok=True)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size
# There is no login, so refuse requests addressed to any other host name. This
# stops DNS rebinding, where a web page points its own domain at 127.0.0.1 and
# then sends mail through this app. Set TRUSTED_HOSTS to serve under another name.
app.config['TRUSTED_HOSTS'] = [
    host.strip()
    for host in os.getenv('TRUSTED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]

@app.before_request
def block_cross_site_writes():
    """Refuse state-changing requests that another web page made the browser send.

    A form on any site can post a file to http://127.0.0.1/upload without a
    CORS preflight, which would let it replace an attachment before it is sent.
    Browsers label such requests; clients like curl send neither header.
    """
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return None

    fetch_site = request.headers.get('Sec-Fetch-Site')
    if fetch_site is not None:
        allowed = fetch_site in ('same-origin', 'none')
    else:
        origin = request.headers.get('Origin')
        allowed = origin is None or urlsplit(origin).netloc == request.host

    if not allowed:
        return jsonify({'error': 'Cross-site request refused'}), 403
    return None

@app.errorhandler(RequestEntityTooLarge)
def request_too_large(e):
    """Answer an oversized upload in JSON, like every other error the page handles.

    Flask's default 413 is an HTML page, so the page's response.json() threw
    and the upload failed without any message.
    """
    limit_mb = app.config['MAX_CONTENT_LENGTH'] // (1024 * 1024)
    return jsonify({'error': f'File too large: the limit is {limit_mb} MB'}), 413

class EmailSender:
    def __init__(self):
        self.smtp_server = "smtp.gmail.com"
        self.smtp_port = 587
        self.sender_email = os.getenv("EMAIL")
        self.password = os.getenv("PASSWORD")

    def is_configured(self):
        return bool(self.sender_email) and bool(self.password)

    @staticmethod
    def _format_recipient(recipient):
        """Write 'José <jose@example.com>' as a header that encodes only the name.

        Assigned as it is, a name with non-ASCII letters makes the email package
        encode the whole value, address included, as one RFC 2047 word. Mail
        programs cannot read an address inside an encoded word, so the message
        arrives with a To line that names no one. formataddr() encodes the name
        and leaves the address readable.
        """
        name, address = getaddresses([recipient])[0]
        return formataddr((name, address))

    def _build_message(self, recipient, subject, body, files):
        msg = MIMEMultipart()
        msg['From'] = self.sender_email
        msg['To'] = self._format_recipient(recipient)
        msg['Subject'] = subject
        msg.attach(MIMEText(body, 'html'))
        for name, data in files:
            part = MIMEApplication(data, Name=name)
            part['Content-Disposition'] = f'attachment; filename="{name}"'
            msg.attach(part)
        return msg

    def send_many(self, recipients, subject, body, attachments=None):
        """Send the message to each recipient separately over one SMTP session.

        Logging in once per recipient made a mailing to a list cost one TLS
        handshake and one login each, and providers such as Gmail lock or
        throttle an account that logs in dozens of times in a row. Returns one
        True/False per recipient; a recipient the server refuses does not stop
        the others.
        """
        results = [False] * len(recipients)
        try:
            files = []
            for attachment in attachments or []:
                # Attachment names come from the client: never allow paths outside UPLOAD_FOLDER
                attachment = secure_filename(attachment)
                with open(os.path.join(app.config['UPLOAD_FOLDER'], attachment), 'rb') as f:
                    files.append((attachment, f.read()))

            with smtplib.SMTP(self.smtp_server, self.smtp_port, timeout=30) as server:
                # Without an explicit context, starttls() accepts any certificate,
                # which would let a machine in the middle read the login password.
                server.starttls(context=ssl.create_default_context())
                server.login(self.sender_email, self.password)
                for index, recipient in enumerate(recipients):
                    try:
                        server.send_message(self._build_message(recipient, subject, body, files))
                    except smtplib.SMTPServerDisconnected:
                        raise  # the rest cannot be sent on this session
                    except smtplib.SMTPException as e:
                        print(f"Error sending email to {recipient!a}: {e}")
                        continue
                    results[index] = True
        except Exception as e:
            print(f"Error sending email: {str(e)}")
        return results

    def send_email(self, recipient, subject, body, attachments=None):
        return self.send_many([recipient], subject, body, attachments)[0]

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def stored_upload_name(original):
    """Return the name to save an allowed upload under.

    secure_filename() keeps only ASCII letters, so '简历.pdf' becomes 'pdf':
    the file loses its extension, and every upload named in another script
    lands on that same name, silently replacing the attachment uploaded
    before it. Give such files a name derived from the original instead.
    """
    name = secure_filename(original)
    if allowed_file(name):
        return name
    extension = original.rsplit('.', 1)[1].lower()
    digest = hashlib.sha256(original.encode('utf-8')).hexdigest()[:12]
    return f'attachment-{digest}.{extension}'

def is_string_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)

def is_single_address(value):
    """True if value names exactly one mailbox, such as 'Ann <ann@example.com>'.

    send_message() takes its recipients from the To header, so a line like
    'a@example.com, b@example.com' would mail everyone in it while the results
    report a single recipient. Line breaks would start new headers.
    """
    if '\r' in value or '\n' in value:
        return False
    addresses = getaddresses([value])
    if len(addresses) != 1:
        return False
    local, _, domain = addresses[0][1].rpartition('@')
    return bool(local) and bool(domain)

def is_uploaded(name):
    name = secure_filename(name)
    return bool(name) and os.path.isfile(os.path.join(app.config['UPLOAD_FOLDER'], name))

@app.route('/')
def home():
    templates = []
    for filename in os.listdir(TEMPLATE_FOLDER):
        if filename.endswith('.json'):
            try:
                with open(os.path.join(TEMPLATE_FOLDER, filename), 'r') as f:
                    template = json.load(f)
                templates.append({
                    'name': template['name'],
                    'subject': template['subject'],
                    'body': template['body']
                })
            except (OSError, ValueError, KeyError, TypeError):
                # Skip unreadable or malformed template files instead of failing the whole page
                print(f"Skipping invalid template file: {filename}")
    return render_template('index.html', templates=templates)

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400
    
    if file and allowed_file(file.filename):
        filename = stored_upload_name(file.filename)
        file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
        return jsonify({'filename': filename})
    
    return jsonify({'error': 'File type not allowed'}), 400

@app.route('/save_template', methods=['POST'])
def save_template():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ('name', 'subject', 'body')):
        return jsonify({'error': 'name, subject and body are required strings'}), 400

    template_name = secure_filename(data['name'])
    if not template_name:
        return jsonify({'error': 'Invalid template name'}), 400

    template_data = {
        'name': data['name'],
        'subject': data['subject'],
        'body': data['body']
    }
    
    with open(os.path.join(TEMPLATE_FOLDER, f'{template_name}.json'), 'w') as f:
        json.dump(template_data, f)
    
    return jsonify({'success': True})

@app.route('/send_emails', methods=['POST'])
def send_emails():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Expected a JSON object'}), 400
    recipients = data.get('recipients', [])
    subject = data.get('subject', '')
    body = data.get('body', '')
    attachments = data.get('attachments', [])

    # Check the whole request before logging in to the mail server: otherwise
    # one bad field fails separately for every recipient, with no reason given.
    if not is_string_list(recipients):
        return jsonify({'error': 'recipients must be a list of addresses'}), 400
    if not isinstance(subject, str) or not isinstance(body, str):
        return jsonify({'error': 'subject and body must be strings'}), 400
    invalid = [r for r in recipients if not is_single_address(r)]
    if invalid:
        return jsonify({'error': f"Not a single email address: {', '.join(map(repr, invalid))}. Put one address on each line."}), 400
    if '\r' in subject or '\n' in subject:
        return jsonify({'error': 'subject must be a single line'}), 400
    if not is_string_list(attachments):
        return jsonify({'error': 'attachments must be a list of file names'}), 400
    missing = [name for name in attachments if not is_uploaded(name)]
    if missing:
        return jsonify({'error': f"Attachment not found: {', '.join(missing)}. Upload it again."}), 400

    sender = EmailSender()
    if not sender.is_configured():
        return jsonify({'error': 'No mail account configured: set EMAIL and PASSWORD in .env'}), 503

    sent = sender.send_many(recipients, subject, body, attachments)
    results = [
        {'email': recipient, 'success': success}
        for recipient, success in zip(recipients, sent)
    ]
    return jsonify({'results': results})

if __name__ == '__main__':
    # The Werkzeug debugger allows code execution: opt in explicitly via FLASK_DEBUG=1
    app.run(debug=os.getenv('FLASK_DEBUG', '0') == '1')