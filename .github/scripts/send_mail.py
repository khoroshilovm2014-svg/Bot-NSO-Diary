import os, smtplib, ssl
from email.message import EmailMessage

user = os.environ["MAIL_USER"]
password = os.environ["MAIL_PASSWORD"]
to = os.environ["TO"]
code = os.environ["CODE"]

text = f"""NSO Diary — код входа {code}

Ваш код: {code}

Введите его на сайте diary-nso.vercel.app.
Код действует 10 минут.

Если вы не запрашивали вход — проигнорируйте письмо.

— NSO Diary
Не является официальным приложением Минобразования НСО"""

html = f"""<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;
background:#F4F7FB;padding:28px 12px">
<table width="100%" cellpadding="0" cellspacing="0" style="max-width:480px;
margin:0 auto;background:#fff;border-radius:20px;overflow:hidden">
<tr><td style="background:linear-gradient(135deg,#0A84FF,#5B3FD1);padding:22px 26px">
<div style="color:#fff;font-size:19px;font-weight:800">NSO Diary</div>
<div style="color:rgba(255,255,255,.82);font-size:12.5px;margin-top:3px">
Дневник, который приятно открывать</div></td></tr>
<tr><td style="padding:26px">
<div style="font-size:14px;color:#6B7280;margin-bottom:14px">Ваш код для входа:</div>
<div style="background:#F5F8FF;border:1.5px solid #DCE8FF;border-radius:14px;
padding:18px;text-align:center"><span style="font-family:ui-monospace,Menlo,monospace;
font-size:30px;font-weight:800;letter-spacing:7px;color:#0A66C2">{code}</span></div>
<div style="font-size:13.5px;color:#3A3A3C;line-height:1.6;margin-top:18px">
Введите его на сайте — и дневник откроется.<br>Код действует <b>10 минут</b>.</div>
<div style="font-size:12.5px;color:#8E8E93;margin-top:16px;padding-top:16px;
border-top:1px solid #EEF1F5">Если вы не запрашивали вход — проигнорируйте письмо.</div>
</td></tr>
<tr><td style="padding:0 26px 24px">
<a href="https://diary-nso.vercel.app" style="display:block;text-align:center;
background:#0A84FF;color:#fff;text-decoration:none;font-size:14.5px;font-weight:700;
padding:14px;border-radius:14px">Открыть дневник</a></td></tr>
<tr><td style="padding:16px 26px;background:#FAFBFD;border-top:1px solid #EEF1F5">
<div style="font-size:11.5px;color:#A0A6B1;line-height:1.6;text-align:center">
NSO Diary · проект ученика 6 «Б» класса<br>
Не является официальным приложением Минобразования НСО</div></td></tr>
</table></div>"""

msg = EmailMessage()
msg["Subject"] = f"NSO Diary — код входа {code}"
msg["From"] = f"NSO Дневник <{user}>"
msg["To"] = to
msg["Reply-To"] = user
msg.set_content(text)
msg.add_alternative(html, subtype="html")

ctx = ssl.create_default_context()
with smtplib.SMTP_SSL("smtp.mail.ru", 465, context=ctx, timeout=40) as s:
    s.login(user, password)
    s.send_message(msg)

print("ПИСЬМО ОТПРАВЛЕНО")
