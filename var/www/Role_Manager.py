#!/usr/bin/env python3
# -*-coding:UTF-8 -*

import os
import secrets
import sys

from functools import wraps
from flask_login import LoginManager, current_user, logout_user, login_required

from flask import abort, current_app, make_response, request, session

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib import ail_audit as audit

login_manager = LoginManager()
login_manager.login_view = 'root.role'


def form_csrf_token(scope):
    key = f'{scope}_csrf'
    if key not in session:
        session[key] = secrets.token_urlsafe(32)
    return session[key]


def validate_form_csrf(scope):
    expected = session.get(f'{scope}_csrf')
    supplied = request.form.getlist('csrf_token')
    if not expected or len(supplied) != 1 or not secrets.compare_digest(expected.encode(), supplied[0].encode()):
        abort(403)


###############################################################
###############          FLASK CACHE         ##################
###############################################################
def no_cache(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        resp = make_response(func(*args, **kwargs))
        resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        resp.headers['Pragma'] = 'no-cache'
        return resp
    return decorated_view
###############################################################
###############################################################
###############################################################

###############################################################
###############       CHECK ROLE ACCESS      ##################
###############################################################

def _access_denied(role):
    audit.log('authentication', current_user.get_user_id(), 'endpoint', 'access_denied', request.endpoint, data={'required_role': role})
    return login_manager.unauthorized()


def login_admin(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        elif not current_user.is_in_role('admin'):
            return _access_denied('admin')
        return func(*args, **kwargs)
    return decorated_view

def login_org_admin(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        elif not current_user.is_in_role('org_admin'):
            return _access_denied('org_admin')
        return func(*args, **kwargs)
    return decorated_view

def login_user(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        elif not current_user.is_in_role('user'):
            return _access_denied('user')
        return func(*args, **kwargs)
    return decorated_view

def login_user_no_api(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        elif not current_user.is_in_role('user_no_api'):
            return _access_denied('user_no_api')
        return func(*args, **kwargs)
    return decorated_view

def login_read_only(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        elif not current_user.is_in_role('read_only'):
            return _access_denied('read_only')
        return func(*args, **kwargs)
    return decorated_view

###############################################################
###############################################################
