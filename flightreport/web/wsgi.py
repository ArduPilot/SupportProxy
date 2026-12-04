"""gunicorn entry point: flightreport.web.wsgi:application"""
from . import create_app

application = create_app()
