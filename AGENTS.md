# Synca project rules

## Project

Django app for booking PG and hostel beds. Roles: student and owner.

- Business logic: core/services.py
- Views: core/views.py (class-based)
- Forms and validation: core/forms.py
- Models: core/models.py
- Templates: templates/ Assets: static/
- Database: MySQL locally

## Stack

Django templates, Bootstrap 5, vanilla JavaScript. HTMX and Alpine.js
are allowed. Do not add React, Vue or a REST framework.

## Rules

- Read the related files before changing them.
- Keep URL names, form field names and CSRF protection.
- static/js/main.js loads modules based on page selectors. If you change
  an ID, class or data attribute, update the JavaScript too.
- Enforce permissions and booking rules on the server.
- Use real database data. No invented ratings, statistics or reviews.
- Never print, edit or commit secrets from .env.
- Never delete the database, migrations or media files.
- Run python manage.py test after each task and report the real result.
