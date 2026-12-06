"""
Dynamic SPA document shell served by FastAPI on GET /.
Keeps all existing .html and .md files in the workspace completely untouched
and avoids creating any new .html files on disk.
"""

APP_SHELL_DOC = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Shiftmate Rx</title>
  <meta name="theme-color" content="#0b7a5e">
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 20 20'%3E%3Crect x='7' width='6' height='20' rx='2' fill='%230b7a5e'/%3E%3Crect y='7' width='20' height='6' rx='2' fill='%230b7a5e'/%3E%3C/svg%3E">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible+Mono:wght@400;600&family=Atkinson+Hyperlegible+Next:wght@400;700&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/static/styles.css">
</head>
<body>
  <div id="app">Loading Shiftmate Rx...</div>
  <script type="module" src="/static/app.js"></script>
</body>
</html>
"""
