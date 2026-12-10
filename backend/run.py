from app import create_app

app = create_app()
app.config['LAN_PORT'] = 5173
app.config['API_PORT'] = 5000

if __name__ == '__main__':
    from werkzeug.serving import is_running_from_reloader
    from app.external_scheduler import start_external_scheduler
    from app.dot_integration import register_connection

    if is_running_from_reloader():
        register_connection(app, 5000)
        start_external_scheduler(app)
    app.run(debug=True)
