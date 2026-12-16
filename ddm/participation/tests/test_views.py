import io
import json
import zipfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings, RequestFactory
from django.urls import reverse
from django.utils import timezone

from ddm.datadonation.models import DataDonation, DonationBlueprint, FileUploader
from ddm.logging.models import ExceptionLogEntry
from ddm.participation.models import Participant
from ddm.participation.views import (
    DataDonationView, ContinuationView, DebriefingView,
    QuestionnaireView, BriefingView, InvalidDonationError
)
from ddm.projects.models import DonationProject, ResearchProfile
from ddm.questionnaire.models import OpenQuestion


User = get_user_model()


@override_settings(DDM_SETTINGS={'EMAIL_PERMISSION_CHECK':  r'.*(\.|@)mail\.com$', })
class ParticipationFlowBaseTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(**{
            'username': 'owner', 'password': '123', 'email': 'owner@mail.com'
        })
        profile = ResearchProfile.objects.create(user=user)

        cls.project_base = DonationProject.objects.create(
            name='Base Project', slug='base', owner=profile)

        cls.project_alt = DonationProject.objects.create(
            name='Alt Project', slug='alt', owner=profile)

        file_uploader = FileUploader.objects.create(
            project=cls.project_base,
            name='basic file uploader',
            upload_type=FileUploader.UploadTypes.SINGLE_FILE
        )

        cls.blueprint = DonationBlueprint.objects.create(
            project=cls.project_base,
            name='donation blueprint',
            expected_fields='"a", "b"',
            file_uploader=file_uploader
        )

        OpenQuestion.objects.create(
            project=cls.project_base,
            blueprint=cls.blueprint,
            name='open question',
            variable_name='open_question'
        )

        # URLs for project with questionnaire.
        slug_base = cls.project_base.slug
        cls.briefing_url = reverse(
            'ddm_participation:briefing', args=[slug_base])
        cls.dd_url = reverse(
            'ddm_participation:datadonation', args=[slug_base])
        cls.quest_url = reverse(
            'ddm_participation:questionnaire', args=[slug_base])
        cls.debriefing_url = reverse(
            'ddm_participation:debriefing', args=[slug_base])

        cls.inactive_info_page = reverse(
            'ddm_participation:project_inactive', args=[slug_base])

        # URLs for project without questionnaire.
        slug_alt = cls.project_alt.slug
        cls.briefing_url_no_quest = reverse(
            'ddm_participation:briefing', args=[slug_alt])
        cls.dd_url_no_quest = reverse(
            'ddm_participation:datadonation', args=[slug_alt])
        cls.quest_url_no_quest = reverse(
            'ddm_participation:questionnaire', args=[slug_alt])
        cls.debriefing_url_no_quest = reverse(
            'ddm_participation:debriefing', args=[slug_alt])

        # URLs for non-existing project.
        cls.briefing_url_invalid = reverse(
            'ddm_participation:briefing', args=['nope'])
        cls.dd_url_invalid = reverse(
            'ddm_participation:datadonation', args=['nope'])
        cls.quest_url_invalid = reverse(
            'ddm_participation:questionnaire', args=['nope'])
        cls.debriefing_url_invalid = reverse(
            'ddm_participation:debriefing', args=['nope'])

    def initialize_project_and_session(self):
        self.client = Client()
        self.client.get(self.briefing_url)
        self.client.get(self.briefing_url_no_quest)

    def get_participant(self, project_id):
        session = self.client.session
        participant_id = session[f'project-{project_id}']['participant_id']
        participant = Participant.objects.get(pk=int(participant_id))
        return participant

    def create_data_donation(self):
        session = self.client.session
        participant_id = session[f'project-{self.project_base.pk}']['participant_id']
        participant = Participant.objects.get(pk=int(participant_id))
        DataDonation.objects.create(
            project=self.project_base,
            blueprint=self.blueprint,
            participant=participant,
            time_submitted=timezone.now(),
            consent=True,
            status='success',
            data='{}'
        )


class TestBriefingView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()

    def test_project_briefing_view_registers_project(self):
        self.client.get(self.briefing_url)
        session = self.client.session
        expected_keys = ['participant_id']
        actual_keys = set(session[f'project-{self.project_base.pk}'].keys())
        assert set(expected_keys).issubset(actual_keys)

    def test_project_briefing_view_registers_participant(self):
        nr_participants_before = len(Participant.objects.all())
        self.client.get(self.briefing_url)
        self.assertGreater(len(Participant.objects.all()), nr_participants_before)

        project_session = self.client.session[f'project-{self.project_base.pk}']
        self.assertIsNotNone(project_session['participant_id'])

    def test_project_briefing_view_extracts_parameter(self):
        self.project_base.expected_url_parameters = 'testparam'
        self.project_base.url_parameter_enabled = True
        self.project_base.save()
        self.client.get(self.briefing_url + '?testparam=okay&altparam=false')
        project_session = self.client.session[f'project-{self.project_base.pk}']
        participant_id = project_session['participant_id']
        participant = Participant.objects.get(pk=participant_id)
        self.assertIn('testparam', participant.extra_data['url_param'])
        self.assertNotIn('altparam', participant.extra_data['url_param'])
        self.assertEqual(participant.extra_data['url_param']['testparam'], 'okay')

    def test_project_briefing_view_GET_valid_url(self):
        response = self.client.get(self.briefing_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, BriefingView.template_name)

    def test_project_briefing_view_GET_invalid_url(self):
        response = self.client.get(self.briefing_url_invalid, follow=True)
        self.assertEqual(response.status_code, 404)

    def test_project_briefing_POST(self):
        response = self.client.post(self.briefing_url)
        participant = self.get_participant(self.project_base.pk)

        self.assertEqual(participant.current_step, 1)
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, self.dd_url)

    def test_project_briefing_consent_yes_POST(self):
        self.project_base.briefing_consent_enabled = True
        self.project_base.save()
        self.client.get(self.briefing_url)
        response = self.client.post(
            self.briefing_url, {'briefing_consent': '1'}, follow=True)

        participant = self.get_participant(self.project_base.pk)
        self.assertEqual(participant.current_step, 1)
        self.assertRedirects(response, self.dd_url)
        self.assertEqual(participant.extra_data['briefing_consent'], '1')

    def test_project_briefing_consent_no_POST(self):
        self.project_base.briefing_consent_enabled = True
        self.project_base.save()
        self.client.get(self.briefing_url)
        response = self.client.post(self.briefing_url, {'briefing_consent': '0'})

        participant = self.get_participant(self.project_base.pk)
        self.assertEqual(participant.current_step, 3)
        self.assertRedirects(response, self.debriefing_url)
        self.assertEqual(participant.extra_data['briefing_consent'], '0')

    def test_project_briefing_consent_invalid_POST(self):
        self.project_base.briefing_consent_enabled = True
        self.project_base.save()
        self.client.get(self.briefing_url)
        response = self.client.post(self.briefing_url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, BriefingView.template_name)

    def test_project_inactive_redirects_to_info_page(self):
        self.project_base.active = False
        self.project_base.save()

        response = self.client.get(self.briefing_url, follow=True)
        self.assertRedirects(response, self.inactive_info_page)

        self.project_base.active = True
        self.project_base.save()

class TestDonationView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()
        self.create_data_donation()
        participant = self.get_participant(self.project_base.pk)
        participant.current_step = 1
        participant.save()

    def initialize_view(self):
        request = RequestFactory().get('/sadf/<slug:slug>/')
        middleware = SessionMiddleware(lambda req: None)
        middleware.process_request(request)
        request.session.save()
        view = DataDonationView()
        view.setup(request, **{'slug': self.project_base.slug})
        return view

    @staticmethod
    def get_zip_file(file_name, file_content):
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            try:
                zip_file.writestr(file_name, file_content.encode('utf-8'))
            except UnicodeEncodeError:
                zip_file.writestr(file_name, file_content.encode('utf-8', errors='replace'))
        zip_buffer.seek(0)
        return zip_buffer

    def test_data_donation_GET_valid_url(self):
        response = self.client.get(self.dd_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, DataDonationView.template_name)

    def test_data_donation_GET_invalid_url(self):
        response = self.client.get(self.dd_url_invalid, follow=True)
        self.assertEqual(response.status_code, 404)

    def test_data_donation_POST_without_data_is_rejected(self):
        response = self.client.post(self.dd_url)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 1)

    def post_donation(self, manifest, data_files):
        zip_file = self.get_zip_file_with_data_files(manifest, data_files)
        upload = SimpleUploadedFile('data.zip', zip_file.read(), 'application/zip')
        return self.client.post(self.dd_url, {'post_data': upload})

    def get_two_blueprint_submission(self):
        blueprint_2 = DonationBlueprint.objects.create(
            project=self.project_base,
            name='second blueprint',
            expected_fields='"a", "b"',
            file_uploader=self.blueprint.file_uploader
        )
        manifest = {
            f'{self.blueprint.pk}': {'consent': True, 'status': 'success'},
            f'{blueprint_2.pk}': {'consent': True, 'status': 'success'},
        }
        data_files = {
            f'blueprint_{self.blueprint.pk}.json': b'[{"a": 1, "b": 2}]',
            f'blueprint_{blueprint_2.pk}.json': b'[{"a": 3, "b": 4}]',
        }
        return manifest, data_files

    def test_data_donation_POST_stores_donation_and_advances_step(self):
        manifest, data_files = self.get_two_blueprint_submission()
        donation_count_before = DataDonation.objects.count()

        response = self.post_donation(manifest, data_files)

        self.assertRedirects(response, self.quest_url, fetch_redirect_response=False)
        self.assertEqual(DataDonation.objects.count(), donation_count_before + 2)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 2)

    def test_data_donation_POST_interrupted_processing_saves_nothing(self):
        # Simulates a failure while the second of two blueprints is processed,
        # after the donation of the first blueprint has already been stored.
        manifest, data_files = self.get_two_blueprint_submission()
        donation_count_before = DataDonation.objects.count()
        original = DataDonationView.encrypt_extracted_data
        calls = []

        def fail_on_second_call(view, unzipped_file, blueprint):
            calls.append(blueprint)
            if len(calls) == 2:
                raise MemoryError()
            return original(view, unzipped_file, blueprint)

        with patch.object(DataDonationView, 'encrypt_extracted_data',
                          autospec=True, side_effect=fail_on_second_call):
            with self.assertRaises(MemoryError):
                self.post_donation(manifest, data_files)

        self.assertEqual(len(calls), 2)
        self.assertEqual(DataDonation.objects.count(), donation_count_before)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 1)

        # The participant can submit the donation again.
        response = self.post_donation(manifest, data_files)
        self.assertRedirects(response, self.quest_url, fetch_redirect_response=False)
        self.assertEqual(DataDonation.objects.count(), donation_count_before + 2)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 2)

    def test_data_donation_POST_invalid_submission_saves_nothing(self):
        # The first blueprint is valid and processed first; the file of the
        # second blueprint is not a JSON array.
        manifest, data_files = self.get_two_blueprint_submission()
        second_file = list(data_files)[1]
        data_files[second_file] = b'{"a": 3}'
        donation_count_before = DataDonation.objects.count()
        exceptions_count_before = ExceptionLogEntry.objects.count()

        response = self.post_donation(manifest, data_files)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(DataDonation.objects.count(), donation_count_before)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 1)
        # The reason is logged although everything else is rolled back.
        self.assertEqual(ExceptionLogEntry.objects.count(), exceptions_count_before + 1)
        last_exception = ExceptionLogEntry.objects.order_by('date').last()
        self.assertEqual(last_exception.project, self.project_base)
        self.assertIn(f'"{second_file}" could not be read', last_exception.message)

        # The participant can submit a valid donation afterwards.
        manifest, data_files = self.get_two_blueprint_submission()
        response = self.post_donation(manifest, data_files)
        self.assertRedirects(response, self.quest_url, fetch_redirect_response=False)
        self.assertEqual(DataDonation.objects.count(), donation_count_before + 2)

    def test_data_donation_POST_invalid_manifest_is_rejected_before_encryption(self):
        manifest, data_files = self.get_two_blueprint_submission()
        second_id = list(manifest)[1]
        del manifest[second_id]['status']

        with patch.object(DataDonationView, 'encrypt_extracted_data') as encrypt:
            response = self.post_donation(manifest, data_files)

        self.assertEqual(response.status_code, 400)
        encrypt.assert_not_called()
        last_exception = ExceptionLogEntry.objects.order_by('date').last()
        self.assertIn(f'Donation validation failed for blueprint {second_id}',
                      last_exception.message)

    def test_data_donation_POST_non_zip_file_is_rejected(self):
        upload = SimpleUploadedFile('data.zip', b'not a zip file', 'application/zip')
        response = self.client.post(self.dd_url, {'post_data': upload})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 1)
        last_exception = ExceptionLogEntry.objects.order_by('date').last()
        self.assertIn('not a zip file', last_exception.message)

    def test_data_donation_POST_after_step_completed_is_not_processed(self):
        participant = self.get_participant(self.project_base.pk)
        participant.current_step = 2
        participant.save()
        manifest, data_files = self.get_two_blueprint_submission()
        donation_count_before = DataDonation.objects.count()

        response = self.post_donation(manifest, data_files)

        self.assertRedirects(response, self.quest_url, fetch_redirect_response=False)
        self.assertEqual(DataDonation.objects.count(), donation_count_before)
        self.assertEqual(self.get_participant(self.project_base.pk).current_step, 2)

    def test_process_uploads_invalid_post_data(self):
        view = self.initialize_view()
        files = {}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'not receive expected data file from client'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_non_zip_file(self):
        view = self.initialize_view()
        files = {'post_data': 'This is not a zip file.'}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'not a zip file'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_zip_file_with_missing_content(self):
        view = self.initialize_view()
        files = {'post_data': self.get_zip_file('invalid_name.json', '{}')}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, '"data_donation.json" is not in namelist'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_invalid_encoding(self):
        view = self.initialize_view()
        invalid_string = 'Hello, 你好, مرحبا, \ud83d'
        files = {'post_data': self.get_zip_file('data_donation.json', invalid_string)}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'decode error in donated data'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_json_error(self):
        view = self.initialize_view()
        files = {'post_data': self.get_zip_file('data_donation.json', '{12: "some data"}')}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'decode error in donated data'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_blueprint_does_not_exist(self):
        view = self.initialize_view()
        files = {'post_data': self.get_zip_file('data_donation.json', '{"12": "some data"}')}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'blueprint with id=12 does not exist'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_malformed_manifest(self):
        manifests = {
            'not an object': '["some data"]',
            'entry not an object': f'{{"{self.blueprint.pk}": null}}',
            'blueprint id not a number': '{"abc": {"consent": true, "status": "success"}}',
        }
        for case, manifest in manifests.items():
            with self.subTest(case=case):
                view = self.initialize_view()
                files = {'post_data': self.get_zip_file('data_donation.json', manifest)}
                with self.assertRaises(InvalidDonationError):
                    view.process_uploads(files)

    def test_process_uploads_valid_post_data(self):
        view = self.initialize_view()
        valid_data = {
            f'{self.blueprint.pk}' : {
                'consent': True,
                'extractedData': [],
                'status': 'complete'
            }
        }
        zip_buffer = self.get_zip_file('data_donation.json', json.dumps(valid_data))
        files = {'post_data': zip_buffer}
        exceptions_count_before = ExceptionLogEntry.objects.count()
        donation_count_before = DataDonation.objects.count()
        view.process_uploads(files)
        exceptions_count_after = ExceptionLogEntry.objects.count()
        donation_count_after = DataDonation.objects.count()
        self.assertEqual(exceptions_count_before, exceptions_count_after)
        self.assertEqual(donation_count_before + 1, donation_count_after)

    @staticmethod
    def get_zip_file_with_data_files(manifest, data_files):
        """
        Creates a zip file as sent by the uploader application:
        'data_donation.json' plus one file per blueprint holding the extracted
        data. data_files maps file names to their content as bytes.
        """
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr('data_donation.json', json.dumps(manifest).encode('utf-8'))
            for file_name, content in data_files.items():
                zip_file.writestr(file_name, content)
        zip_buffer.seek(0)
        return zip_buffer

    def get_last_donation_data(self):
        donation = DataDonation.objects.order_by('pk').last()
        return donation.get_decrypted_data(
            self.project_base.secret_key, self.project_base.get_salt())

    def test_process_uploads_valid_post_data_with_data_file(self):
        view = self.initialize_view()
        extracted_data = [{'a': 'some text ä😀', 'b': i} for i in range(200)]
        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        data_files = {
            f'blueprint_{self.blueprint.pk}.json':
                json.dumps(extracted_data, ensure_ascii=False).encode('utf-8')
        }
        files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}

        exceptions_count_before = ExceptionLogEntry.objects.count()
        donation_count_before = DataDonation.objects.count()
        view.process_uploads(files)
        self.assertEqual(exceptions_count_before, ExceptionLogEntry.objects.count())
        self.assertEqual(donation_count_before + 1, DataDonation.objects.count())

        donation = DataDonation.objects.order_by('pk').last()
        self.assertEqual(donation.blueprint, self.blueprint)
        self.assertTrue(donation.consent)
        self.assertEqual(donation.status, 'success')
        self.assertEqual(self.get_last_donation_data(), extracted_data)

    def test_process_uploads_data_file_is_read_in_multiple_chunks(self):
        view = self.initialize_view()
        extracted_data = [{'a': 'some text ä😀', 'b': i} for i in range(20)]
        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        data_files = {
            f'blueprint_{self.blueprint.pk}.json':
                json.dumps(extracted_data, ensure_ascii=False).encode('utf-8')
        }
        files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}

        exceptions_count_before = ExceptionLogEntry.objects.count()
        # A chunk size of 5 bytes splits multibyte characters across chunks.
        with patch('ddm.participation.views.ENCRYPTION_CHUNK_SIZE', 5):
            view.process_uploads(files)
        self.assertEqual(exceptions_count_before, ExceptionLogEntry.objects.count())
        self.assertEqual(self.get_last_donation_data(), extracted_data)

    def test_process_uploads_empty_data_file(self):
        view = self.initialize_view()
        manifest = {f'{self.blueprint.pk}': {'consent': False, 'status': 'success'}}
        data_files = {f'blueprint_{self.blueprint.pk}.json': b'[]'}
        files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}

        donation_count_before = DataDonation.objects.count()
        view.process_uploads(files)
        self.assertEqual(donation_count_before + 1, DataDonation.objects.count())
        self.assertFalse(DataDonation.objects.order_by('pk').last().consent)
        self.assertEqual(self.get_last_donation_data(), [])

    def test_process_uploads_missing_data_file(self):
        view = self.initialize_view()
        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        files = {'post_data': self.get_zip_file_with_data_files(manifest, {})}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, 'is not in namelist'):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_process_uploads_invalid_data_file(self):
        invalid_contents = {
            'truncated utf-8': '["some data ä"]'.encode('utf-8')[:-3],
            'not an array': b'{"some": "data"}',
            'empty': b'',
        }
        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        for case, content in invalid_contents.items():
            with self.subTest(case=case):
                view = self.initialize_view()
                data_files = {f'blueprint_{self.blueprint.pk}.json': content}
                files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}

                donation_count_before = DataDonation.objects.count()
                with self.assertRaisesMessage(InvalidDonationError, 'could not be read'):
                    view.process_uploads(files)
                self.assertEqual(donation_count_before, DataDonation.objects.count())

    @staticmethod
    def encode_with_separate_surrogates(text):
        """
        Encodes characters outside the Basic Multilingual Plane as two
        separately encoded surrogates. This is what JSZip does in the browser
        when one of its chunk boundaries falls between the two surrogates.
        """
        encoded = b''
        for char in text:
            if ord(char) < 0x10000:
                encoded += char.encode('utf-8')
            else:
                utf16 = char.encode('utf-16-be')
                for surrogate in (utf16[:2], utf16[2:]):
                    encoded += chr(int.from_bytes(surrogate, 'big')).encode('utf-8', 'surrogatepass')
        return encoded

    def test_process_uploads_data_file_with_separately_encoded_surrogates(self):
        extracted_data = [{'a': 'Zürich café 😀 日本語', 'b': i} for i in range(50)]
        content = self.encode_with_separate_surrogates(json.dumps(extracted_data, ensure_ascii=False))
        with self.assertRaises(UnicodeDecodeError):
            content.decode('utf-8')

        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        data_files = {f'blueprint_{self.blueprint.pk}.json': content}
        # A chunk size of 5 bytes also splits the surrogates across chunks.
        for chunk_size in [5, 3 * 1024 * 1024]:
            with self.subTest(chunk_size=chunk_size):
                view = self.initialize_view()
                files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}
                exceptions_count_before = ExceptionLogEntry.objects.count()
                donation_count_before = DataDonation.objects.count()
                with patch('ddm.participation.views.ENCRYPTION_CHUNK_SIZE', chunk_size):
                    view.process_uploads(files)
                self.assertEqual(exceptions_count_before, ExceptionLogEntry.objects.count())
                self.assertEqual(donation_count_before + 1, DataDonation.objects.count())
                self.assertEqual(self.get_last_donation_data(), extracted_data)

    def test_process_uploads_data_file_with_invalid_utf8_is_stored(self):
        view = self.initialize_view()
        manifest = {f'{self.blueprint.pk}': {'consent': True, 'status': 'success'}}
        data_files = {f'blueprint_{self.blueprint.pk}.json': b'["some data \xff", "more \xed\xa0\xbd data"]'}
        files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}

        exceptions_count_before = ExceptionLogEntry.objects.count()
        donation_count_before = DataDonation.objects.count()
        view.process_uploads(files)
        last_exception = ExceptionLogEntry.objects.order_by('date').last()
        self.assertEqual(exceptions_count_before + 1, ExceptionLogEntry.objects.count())
        self.assertIn('contained invalid UTF-8 data', last_exception.message)
        self.assertEqual(donation_count_before + 1, DataDonation.objects.count())
        self.assertEqual(self.get_last_donation_data(), ['some data \ufffd', 'more \ufffd data'])

    def test_process_uploads_previous_layout_with_separately_encoded_surrogates(self):
        view = self.initialize_view()
        extracted_data = [{'a': 'Zürich café 😀 日本語', 'b': 1}]
        post_data = {f'{self.blueprint.pk}': {
            'consent': True, 'extractedData': extracted_data, 'status': 'success'}}
        content = self.encode_with_separate_surrogates(json.dumps(post_data, ensure_ascii=False))
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr('data_donation.json', content)
        zip_buffer.seek(0)

        exceptions_count_before = ExceptionLogEntry.objects.count()
        donation_count_before = DataDonation.objects.count()
        view.process_uploads({'post_data': zip_buffer})
        self.assertEqual(exceptions_count_before, ExceptionLogEntry.objects.count())
        self.assertEqual(donation_count_before + 1, DataDonation.objects.count())
        self.assertEqual(self.get_last_donation_data(), extracted_data)

    def test_process_uploads_previous_layout_falls_back_to_latin1(self):
        view = self.initialize_view()
        post_data = {f'{self.blueprint.pk}': {
            'consent': True, 'extractedData': [{'a': 'Zürich'}], 'status': 'success'}}
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr('data_donation.json', json.dumps(post_data, ensure_ascii=False).encode('latin-1'))
        zip_buffer.seek(0)

        donation_count_before = DataDonation.objects.count()
        view.process_uploads({'post_data': zip_buffer})
        self.assertEqual(donation_count_before + 1, DataDonation.objects.count())
        self.assertEqual(self.get_last_donation_data(), [{'a': 'Zürich'}])

    def test_process_uploads_data_file_with_missing_information(self):
        view = self.initialize_view()
        manifest = {f'{self.blueprint.pk}': {'consent': True}}
        data_files = {f'blueprint_{self.blueprint.pk}.json': b'["some data"]'}
        files = {'post_data': self.get_zip_file_with_data_files(manifest, data_files)}
        donation_count_before = DataDonation.objects.count()
        with self.assertRaisesMessage(InvalidDonationError, "Missing fields: ['status']"):
            view.process_uploads(files)
        self.assertEqual(donation_count_before, DataDonation.objects.count())

    def test_project_inactive_redirects_to_info_page(self):
        self.project_base.active = False
        self.project_base.save()

        response = self.client.get(self.dd_url)
        self.assertRedirects(response, self.inactive_info_page)

        self.project_base.active = True
        self.project_base.save()

class TestQuestionnaireView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()
        self.create_data_donation()

        participant_base = self.get_participant(self.project_base.pk)
        participant_base.current_step = 2
        participant_base.save()

        participant_alt = self.get_participant(self.project_alt.pk)
        participant_alt.current_step = 2
        participant_alt.save()

    def test_questionnaire_GET_valid_url(self):
        response = self.client.get(self.quest_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, QuestionnaireView.template_name)

    def test_questionnaire_GET_invalid_url(self):
        response = self.client.get(self.quest_url_invalid, follow=True)
        self.assertEqual(response.status_code, 404)

    def test_questionnaire_GET_no_questionnaire(self):
        response = self.client.get(self.quest_url_no_quest)
        self.assertRedirects(response, self.debriefing_url_no_quest)

    def test_questionnaire_POST_redirect(self):
        response = self.client.post(self.quest_url)
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, self.debriefing_url)

    def test_project_inactive_redirects_to_info_page(self):
        self.project_base.active = False
        self.project_base.save()

        response = self.client.get(self.quest_url)
        self.assertRedirects(response, self.inactive_info_page)

        self.project_base.active = True
        self.project_base.save()

class TestDebriefingView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()

        participant = self.get_participant(self.project_base.pk)
        participant.current_step = 3
        participant.save()

    def test_project_debriefing_GET_valid_url(self):
        response = self.client.get(self.debriefing_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, DebriefingView.template_name)

    def test_project_debriefing_GET_invalid_url(self):
        response = self.client.get(self.debriefing_url_invalid, follow=True)
        self.assertEqual(response.status_code, 404)

    def test_project_inactive_redirects_to_info_page(self):
        self.project_base.active = False
        self.project_base.save()

        response = self.client.get(self.debriefing_url)
        self.assertRedirects(response, self.inactive_info_page)

        self.project_base.active = True
        self.project_base.save()

class TestRedirect(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()
        self.project_base.redirect_enabled = True
        self.project_base.url_parameter_enabled = True
        self.project_base.save()

    def test_redirect_single_parameter(self):
        self.project_base.expected_url_parameters = 'testparam'
        self.project_base.redirect_target = 'http://test.test/?para={{url_parameter.testparam}}'
        self.project_base.save()

        self.client.get(self.briefing_url + '?testparam=test')

        participant = self.get_participant(self.project_base.pk)
        participant.current_step = 3
        participant.save()

        response = self.client.get(self.debriefing_url)
        self.assertEqual(
            response.context['redirect_target'],
            'http://test.test/?para=test'
        )

    def test_redirect_multiple_parameters(self):
        self.project_base.expected_url_parameters = 'testparam;testparam2'
        self.project_base.redirect_target = (
            'http://test.test/?para={{url_parameter.testparam}}&'
            'para2={{url_parameter.testparam2}}'
        )
        self.project_base.save()
        self.client.get(self.briefing_url + '?testparam=test&testparam2=test2')

        participant = self.get_participant(self.project_base.pk)
        participant.current_step = 3
        participant.save()

        response = self.client.get(self.debriefing_url)
        self.assertEqual(
            response.context['redirect_target'],
            'http://test.test/?para=test&para2=test2'
        )


class TestContinuationView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()

    def test_render_without_participant(self):
        new_client = Client()
        url = reverse(
            'ddm_participation:continuation',
            args=[self.project_base.slug]
        )
        response = new_client.get(url, data={'p': 'some-non-existing-id'}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, ContinuationView.template_name)

    def test_redirect_continuation(self):
        self.client.get(self.briefing_url)
        self.client.post(self.briefing_url)
        self.client.get(self.dd_url)
        participant = self.get_participant(self.project_base.pk)
        url = reverse(
            'ddm_participation:continuation',
            args=[self.project_base.slug]
        )
        new_client = Client()
        response = new_client.get(url, data={'p': participant.external_id}, follow=True)
        self.assertRedirects(response, self.dd_url)


class TestParticipationRedirectView(ParticipationFlowBaseTestCase):

    def setUp(self):
        super().setUp()
        self.initialize_project_and_session()

    def test_url_without_step_redirects_to_briefing(self):
        url_input = reverse(
            'ddm_participation:redirect',
            args=[self.project_base.slug]
        )
        url_expected = reverse(
            'ddm_participation:briefing',
            args=[self.project_base.slug]
        )
        new_client = Client()
        response = new_client.get(url_input, follow=True)
        self.assertRedirects(response, url_expected)

    def test_url_without_step_redirects_to_briefing_with_query_string(self):
        query_string = '?param1=A&param2=B'
        url_input = reverse(
            'ddm_participation:redirect',
            args=[self.project_base.slug]
        ) + query_string
        url_expected = reverse(
            'ddm_participation:briefing',
            args=[self.project_base.slug]
        ) + query_string
        new_client = Client()
        response = new_client.get(url_input, follow=True)
        self.assertRedirects(response, url_expected)
