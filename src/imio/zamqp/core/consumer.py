# encoding: utf-8

from imio.esign.utils import get_session_annotation
from imio.zamqp.core import base
from plone import api
from plone.dexterity.utils import createContentInContainer
from plone.namedfile.file import NamedBlobFile
from requests.auth import HTTPBasicAuth
from zope.component.hooks import getSite
from zope.globalrequest import getRequest

import cPickle
import hashlib
import logging
import requests
import transaction


log = logging.getLogger('imio.zamqp.core')
# states of an esign session whose signed files may be returned by Paraphéo.
# Files should come back when the session is "returned", but the session state is updated by the
# imio.esign external_session_feedback service, another channel than the files coming through AMQP:
# keep the other live states in case a state feedback was lost, and "errored" as a notification error
# does not stop the session in Paraphéo
ESIGN_RETURNING_STATES = ("sent", "to_sign", "signed", "returned", "errored")


def consume(consumer_class, folder, document_type, message):
    """ """
    doc = consumer_class(folder, document_type, message)
    doc.create_or_update()
    transaction.commit()
    message.ack()


class Dummy(object):

    def __init__(self, context, request):
        self.context = context
        self.request = request


class DMSMainFile(object):

    def __init__(self, folder, document_type, message):
        self.folder = self.site.unrestrictedTraverse(folder)
        self.document_type = document_type
        self.obj = base.MessageAdapter(cPickle.loads(message.body))
        self.metadata = self.obj.metadata.copy()
        self.context = Dummy(self.folder, getRequest())
        self.scan_fields = {'scan_id': '',
                            'pages_number': '',
                            'scan_date': '',
                            'scan_user': '',
                            'scanner': ''}
        self.scan_fields['version'] = self.obj.version
        keys = self.metadata.keys()
        for key in keys:
            if key in self.scan_fields:
                self.scan_fields[key] = self.metadata.pop(key)

    @property
    def site(self):
        return getSite()

    @property
    def file_portal_types(self):
        return ['dmsmainfile']

    @property
    def creation_file_portal_type(self):
        return self.file_portal_types[0]

    @property
    def existing_file(self):
        result = self.site.portal_catalog(
            portal_type=self.file_portal_types,
            scan_id=self.scan_fields.get('scan_id'),
        )
        if result:
            return result[0].getObject()

    @property
    def file_content(self):
        url = '%s/file/%s/%s/%s' % (base.get_config('ws_url'),
                                    self.obj.client_id,
                                    self.obj.external_id,
                                    self.obj.version)
        r = requests.get(url, auth=self.http_auth)
        if r.status_code != 200:
            raise ValueError("HTTP error : %s on '%s'" % (r.status_code, url))
        if hashlib.md5(r.content).hexdigest() != self.obj.file_md5:
            raise ValueError("MD5 doesn't match")
        return r.content

    @property
    def http_auth(self):
        return HTTPBasicAuth(base.get_config('ws_login'),
                             base.get_config('ws_password'))

    @property
    def obj_file(self):
        return NamedBlobFile(self.file_content, filename=self.obj.filename)

    def create_or_update(self):
        obj_file = self.obj_file
        the_file = self.existing_file
        if the_file:
            self.update(the_file, obj_file)
        else:
            self.create(obj_file)

    def set_scan_attr(self, main_file):
        for key, value in self.scan_fields.items():
            if value:
                setattr(main_file, key, value)
        main_file.reindexObject(idxs=('scan_id',))

    def update(self, the_file, obj_file):
        if self.obj.version < getattr(the_file, 'version', 1):
            log.info("file not updated due to an oldest version (scan_id: {0})".format(the_file.scan_id))
            return
        container = the_file.aq_parent
        api.content.delete(obj=the_file)
        self._updateContainer(container)
        new_file = self._upload_file(container, obj_file)
        self.set_scan_attr(new_file)
        container.reindexObject()
        log.info("file has been updated (scan_id: {0})".format(new_file.scan_id))

    def _updateContainer(self, container):
        """Update container if necessary."""
        return

    def _upload_file(self, document, obj_file):
        extra_data = self._upload_file_extra_data()
        new_file = createContentInContainer(
            document,
            self.creation_file_portal_type,
            title=self.metadata.get('file_title'),
            file=obj_file,
            **extra_data
        )
        return new_file

    def _upload_file_extra_data(self):
        """ """
        return {}

    def create(self, obj_file):
        raise NotImplementedError

    def _is_esign_file_awaited(self, uid):
        """
        Is the signed file uid awaited by its esign session?

        It is not when the file is not in a session (the session was deleted or the file removed from it),
        when its session was not sent to Paraphéo or is over (see ESIGN_RETURNING_STATES)
        or when the file was already received. Updating it would overwrite it with the version
        signed in a session deleted in the application but not in Paraphéo.

        The returned file does not tell the session it was signed in, only its scan_id.
        So when the file was added since to another session sent to Paraphéo, a file returned
        by the deleted session can not be told apart from an awaited one and is accepted.
        This relies on imio.esign, where only a Manager may delete a session live in Paraphéo
        or remove files from it, see imio.esign.utils.may_remove_session_files.

        This function assumes we are treating a file from eSigning, see _update_esign_session.

        :param uid: UID of the returned signed file
        :return: True if the file may be updated
        """
        sessions = get_session_annotation()
        session = sessions["sessions"].get(sessions["uids"].get(uid))
        if session is None or session["state"] not in ESIGN_RETURNING_STATES:
            return False
        return any(fdic["uid"] == uid and fdic["status"] != "received" for fdic in session["files"])

    def _update_esign_session(self, uid):
        """
        Mark the file uid as received in its esign session,
        setting the session state to "finalized" when all files are received.

        This function assumes we are treating a file from eSigning.
        To avoid misuse, wrap this function in a condition.
        ```python
        if self.obj.metadata["scanner"] == u"_api_esign_":
            self._update_esign_session(uid)
        ```

        :param uid: UID of the returned signed file as stored in the session annotation.
        :return: True on success, False if uid is not found in the session annotation.
        """
        sessions = get_session_annotation()
        if uid not in sessions["uids"]:
            log.error(u"file not found in sessions: esign uid '{}'".format(uid))
            return False

        session_id = sessions["uids"][uid]
        if session_id not in sessions["sessions"]:
            log.error(
                u"session not found: document uid '{}' references missing session '{}'".format(uid, session_id)
            )
            return False

        files = sessions["sessions"][session_id]["files"]
        file_info = [fdic for fdic in files if fdic["uid"] == uid]
        if not file_info:
            log.error(
                u"file info not found in sessions: esign uid '{}' in session '{}'".format(uid, session_id)
            )
            return False

        file_info[0]["status"] = "received"
        if all(fdic["status"] == "received" for fdic in files):
            sessions["sessions"][session_id]["state"] = "finalized"

        return True
