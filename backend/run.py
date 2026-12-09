from app import create_app

app = create_app()
app.config['LAN_PORT'] = 5173

if __name__ == '__main__':
    from werkzeug.serving import is_running_from_reloader
    from app.external_scheduler import start_external_scheduler

    if is_running_from_reloader():
        start_external_scheduler(app)
    app.run(debug=True)
