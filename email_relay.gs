// REZORA email relay: sends the sign-in code from YOUR Gmail over HTTPS, so it works on networks that block SMTP.
// 1) Go to https://script.google.com > New project > delete the sample code > paste this whole file.
// 2) Change SECRET below to any long random text (the same text goes into MAIL_WEBHOOK_SECRET in .env).
// 3) Deploy > New deployment > type: Web app > Execute as: Me > Who has access: Anyone > Deploy. Allow the permissions.
// 4) Copy the Web app URL (starts with https://script.google.com/macros/s/...) into MAIL_WEBHOOK_URL in .env.
const SECRET = 'CHANGE_THIS_TO_A_LONG_RANDOM_SECRET';

function doPost(e) {
  try {
    const d = JSON.parse(e.postData.contents);
    if (d.secret !== SECRET) return reply({ ok: false, error: 'bad secret' });
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(d.to)) return reply({ ok: false, error: 'bad address' });
    MailApp.sendEmail({ to: d.to, subject: d.subject, body: d.text, htmlBody: d.html, name: 'REZORA' });
    return reply({ ok: true });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  }
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
