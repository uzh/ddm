import json
import zipfile
from json import JSONDecodeError

from django.conf import settings
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseRedirect
from django.shortcuts import redirect, reverse
from django.utils import timezone
from django.utils.datastructures import MultiValueDictKeyError
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView
from django.views.generic.detail import DetailView
from django.views.decorators.cache import cache_page

from ddm.core.utils.encoding import Utf8Repairer, decode_utf8_with_repair
from ddm.core.utils.user_content.template import render_user_content
from ddm.datadonation.models import DonationBlueprint, FileUploader
from ddm.encryption.models import Encryption, ENCRYPTION_CHUNK_SIZE
from ddm.logging.utils import log_server_exception
from ddm.participation.models import Participant
from ddm.projects.models import DonationProject
from ddm.projects.service import (
    get_url_parameters, get_participant_variables, get_donation_variables
)
from ddm.questionnaire.services import (
    save_questionnaire_response_to_db, create_questionnaire_config,
    create_filter_config
)


def get_participation_session_id(project):
    """
    Return id under which project related information is stored in a
    participant's session.
    """
    return f'project-{project.pk}'


def create_participation_session(request, project):
    """ Creates a new participation session if none does yet exist. """
    session_id = get_participation_session_id(project)

    if not request.session.get(session_id):
        participant = Participant.objects.create(
            project=project,
            start_time=timezone.now()
        )
        request.session[session_id] = {'participant_id': participant.id}
        request.session.modified = True
    return


class ParticipationFlowBaseView(DetailView):
    """
    Base class for participation flow views that implements base get and post
    methods, redirects and session management.
    """
    model = DonationProject
    context_object_name = 'project'

    steps = [
        'ddm_participation:briefing',
        'ddm_participation:datadonation',
        'ddm_participation:questionnaire',
        'ddm_participation:debriefing'
    ]
    participant = None
    current_step = None
    step_name = None

    def setup(self, request, *args, **kwargs):
        """ Initialize attributes shared by all participation steps. """
        super().setup(request, *args, **kwargs)
        self._initialize_values(request)

    def get(self, request, *args, **kwargs):
        # Check if project is active.
        if not self.object.active:
            return redirect(
                'ddm_participation:project_inactive', slug=self.object.slug)

        # Redirect to previous step if necessary.
        if not self.steps[self.current_step] == self.step_name:
            return redirect(self.steps[self.current_step], slug=self.object.slug)

        # Render current view.
        context = self.get_context_data(object=self.object)
        self.extra_before_render(request)
        return self.render_to_response(context)

    def post(self, request, *arges, **kwargs):
        # Account for 'page back' action in browser
        if self.steps[self.current_step] == self.step_name:
            self.set_step_completed()
            return redirect(
                self.steps[self.current_step + 1], slug=self.object.slug)
        else:
            return redirect(
                self.steps[self.current_step], slug=self.object.slug)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'default_header_left': getattr(settings, 'DDM_DEFAULT_HEADER_IMG_LEFT', None),
            'default_header_right': getattr(settings, 'DDM_DEFAULT_HEADER_IMG_RIGHT', None),
        })
        return context

    def get_participant_from_session(self, request):
        """
        Gets participant from session. If participant has not yet been created,
        creates new participant and saves it to session.
        """
        session_id = get_participation_session_id(self.object)
        participant_id = request.session[session_id]['participant_id']
        try:
            participant = Participant.objects.get(pk=participant_id)
        except Participant.DoesNotExist:
            participant = Participant.objects.create(
                project=self.object,
                start_time=timezone.now()
            )
            request.session[session_id]['participant_id'] = participant.id
            request.session.modified = True
        return participant

    @staticmethod
    def get_current_step_from_participant(participant):
        """
        Gets current step from information stored in participant's session.
        """
        step = participant.current_step
        if step is None:
            current_step = 0
            participant.current_step = 0
            participant.save()
        else:
            current_step = step
        return current_step

    def set_step_completed(self):
        """
        Updates the last_completed_step attribute in current session.
        """
        self.participant.current_step += 1
        self.participant.save()
        return

    def extra_before_render(self, request):
        """
        Placeholder for stage specific code executed before rendering the
        response.
        """
        pass

    def _initialize_values(self, request):
        self.object = self.get_object()
        create_participation_session(request, self.object)
        self.participant = self.get_participant_from_session(request)
        self.current_step = self.get_current_step_from_participant(self.participant)
        return


def participation_redirect_view(request, slug):
    """
    Redirect user to briefing page if url does not contain a step indicator.
    """
    redirect_url = reverse('ddm_participation:briefing', args=[slug])
    query_string = request.META.get('QUERY_STRING', '')
    return redirect(f'{redirect_url}?{query_string}')


class BriefingView(ParticipationFlowBaseView):
    template_name = 'ddm_participation/briefing.html'
    step_name = 'ddm_participation:briefing'

    def post(self, request, *args, **kwargs):
        """
        Checks whether participant has provided briefing consent to continue with
        the study. If briefing consent is not given, redirects to end page.
        If briefing consent is not within the expected values, the briefing page
        is again returned with a form error.
        """
        # Check briefing consent if enabled for project.
        if self.get_object().briefing_consent_enabled:
            return self.check_consent(request, **kwargs)

        return super().post(request, **kwargs)

    def check_consent(self, request, **kwargs):
        """
        Checks whether post data contains information on briefing consent.
        Renders briefing view with error message if consent information is invalid.
        Renders debriefing view if no consent has been given.
        Renders next step if consent has been given.
        """
        # Check that answer has been provided and is valid.
        consent = request.POST.get('briefing_consent', None)
        if consent not in ['0', '1']:
            # Render briefing view again with error message.
            context = self.get_context_data(object=self.object)
            context.update({'briefing_error': True})
            return self.render_to_response(context)

        # Save consent to participant data.
        self.participant.extra_data['briefing_consent'] = consent
        self.participant.save()

        if consent == '0':
            # Redirect to debriefing page.
            self.participant.current_step = len(self.steps) - 1
            self.participant.save()
            return redirect(self.steps[-1], slug=self.object.slug)
        else:
            return super().post(request, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.object.url_parameter_enabled:
            self.extract_url_parameter()
        context['participant'] = self.participant
        participant_info = self.participant.get_context_data()
        context['briefing'] = render_user_content(self.object.briefing_text, participant_info)
        return context

    def extract_url_parameter(self):
        """
        Extract URL parameters on first call of the view and save to
        participant.extra_data.
        """
        if not self.participant.extra_data['url_param']:
            for param in self.object.get_expected_url_parameters():
                self.participant.extra_data['url_param'][param] = self.request.GET.get(param, None)
            self.participant.save()
        return


class InvalidDonationError(Exception):
    """
    Raised if a submitted data donation does not have the layout expected from
    the uploader application. The message describes the problem for the
    project's exception log.
    """


@method_decorator(cache_page(0), name='dispatch')
class DataDonationView(ParticipationFlowBaseView):
    template_name = 'ddm_participation/data_donation.html'
    step_name = 'ddm_participation:datadonation'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['uploader_configs'] = self.get_uploader_configs()
        context['project_url_id'] = self.object.url_id
        context['custom_translations'] = json.dumps(self.object.custom_uploader_translations)
        return context

    def get_uploader_configs(self):
        project_uploaders = FileUploader.objects.filter(project=self.object)
        uploader_configs = [fu.get_configs(self.participant.get_context_data()) for fu in project_uploaders]
        return json.dumps(uploader_configs)

    def post(self, request, *args, **kwargs):
        """
        Stores the submitted data donation and forwards the participant to the
        next step.

        The participant only advances to the next step once the donation has
        been processed. If processing does not complete (e.g., because the
        server process runs out of memory or times out), neither the step nor
        any part of the donation is saved, so that the participant stays on
        the data donation page and can submit the donation again.

        The same applies if the submission is invalid (e.g., it is not a zip
        file or the data of a blueprint is missing): Nothing is saved, the
        reason is logged in the project's exception log and the server answers
        with status 400. In both cases, the uploader application does not
        receive a redirect and shows an error message to the participant.

        Submissions received after the participant has already advanced (e.g.,
        a resubmission after the response of a processed submission did not
        reach the browser) are not processed again.
        """
        if self.steps[self.current_step] != self.step_name:
            return redirect(self.steps[self.current_step], slug=self.object.slug)

        try:
            with transaction.atomic():
                self.process_uploads(request.FILES)
                self.set_step_completed()
        except InvalidDonationError as e:
            # Logged after the rollback, as the entry would be rolled back too.
            log_server_exception(self.object, f'Data Donation Processing Exception: {e}')
            return HttpResponseBadRequest('The data donation could not be processed.')
        redirect_url = reverse(self.steps[self.current_step + 1], kwargs={'slug': self.object.slug})
        return HttpResponseRedirect(redirect_url)

    def process_uploads(self, files):
        """
        Processes the zip file sent by the uploader application.

        The zip file is expected to contain a file 'data_donation.json' that
        holds one entry per blueprint ID with the keys 'consent' and 'status'.
        The data extracted for a blueprint is expected as a JSON array in a
        separate file 'blueprint_<blueprint ID>.json'. This file is encrypted
        in chunks while it is read from the zip file and is never parsed.

        For compatibility with previous versions of the uploader application,
        entries that directly hold the extracted data under the key
        'extractedData' are still accepted.

        Raises InvalidDonationError, if the submission does not have this
        layout. All entries of 'data_donation.json' are validated before any
        data is encrypted, so that an invalid submission is rejected early.
        """
        try:
            file = files['post_data']
        except (MultiValueDictKeyError, KeyError) as e:
            raise InvalidDonationError(
                f'Did not receive expected data file from client. {e}')

        if not zipfile.is_zipfile(file):
            raise InvalidDonationError('Data file received from client is not a zip file.')

        # Check if zip file contains expected file.
        unzipped_file = zipfile.ZipFile(file, 'r')
        if 'data_donation.json' not in unzipped_file.namelist():
            raise InvalidDonationError('"data_donation.json" is not in namelist.')

        # Process donation data.
        try:
            file_data = json.loads(unzipped_file.read('data_donation.json').decode('utf-8'))
        except UnicodeDecodeError:
            try:
                file_data = json.loads(self.decode_invalid_utf8(
                    unzipped_file.read('data_donation.json')))
            except ValueError:
                raise InvalidDonationError(
                    'Donated data could not be decoded - tried both utf-8 and latin-1 decoding.')
        except JSONDecodeError:
            raise InvalidDonationError('JSON decode error in donated data.')

        if not isinstance(file_data, dict):
            raise InvalidDonationError(
                '"data_donation.json" does not hold one entry per blueprint.')

        uploads = [self.get_valid_upload(blueprint_id, blueprint_data, unzipped_file)
                   for blueprint_id, blueprint_data in file_data.items()]

        for blueprint, blueprint_data in uploads:
            if 'extractedData' in blueprint_data:
                blueprint.process_donation(blueprint_data, self.participant)
            else:
                encrypted_data = self.encrypt_extracted_data(unzipped_file, blueprint)
                blueprint.process_donation(
                    blueprint_data, self.participant, encrypted_data=encrypted_data)

    def get_valid_upload(self, blueprint_id, blueprint_data, unzipped_file):
        """
        Validates the entry of 'data_donation.json' for one blueprint without
        reading the extracted data.

        Returns a tuple of the blueprint and the entry. Raises
        InvalidDonationError, if the blueprint does not belong to this project,
        if the entry lacks a key or if the file holding the extracted data is
        missing.
        """
        try:
            blueprint = DonationBlueprint.objects.get(pk=blueprint_id, project=self.object)
        except (DonationBlueprint.DoesNotExist, ValueError):
            raise InvalidDonationError(
                f'Referenced blueprint with id={blueprint_id} does not exist '
                'for this project.')

        if not isinstance(blueprint_data, dict):
            raise InvalidDonationError(
                f'Donation data for blueprint {blueprint.pk} is not an object.')

        expected_fields = ['consent', 'status']
        if 'extractedData' not in blueprint_data:
            file_name = f'blueprint_{blueprint.pk}.json'
            if file_name not in unzipped_file.namelist():
                raise InvalidDonationError(
                    f'Expected file "{file_name}" is not in namelist.')
        missing_fields = [f for f in expected_fields if f not in blueprint_data]
        if missing_fields:
            raise InvalidDonationError(
                f'Donation validation failed for blueprint {blueprint.pk}: '
                f'Donation data does not contain the expected information. '
                f'Missing fields: {missing_fields}.')
        return blueprint, blueprint_data

    @staticmethod
    def decode_invalid_utf8(data):
        """
        Decodes data that is not valid UTF-8.

        Previous versions of the uploader application may send characters
        outside the Basic Multilingual Plane (e.g., emojis) as separately
        encoded surrogates. These are restored without loss. If the data is
        invalid for another reason, it is decoded as latin-1.
        """
        try:
            return decode_utf8_with_repair(data, replace_invalid=False)[0]
        except UnicodeDecodeError:
            return data.decode('latin-1')

    def encrypt_extracted_data(self, unzipped_file, blueprint):
        """
        Reads the data extracted for the given blueprint from the uploaded zip
        file and encrypts it chunk by chunk.

        Data that is not valid UTF-8 is repaired and stored nonetheless (see
        read_json_array_chunks()).

        Returns the encrypted data. Raises InvalidDonationError, if the data
        cannot be read or is not enclosed in square brackets.
        """
        file_name = f'blueprint_{blueprint.pk}.json'
        encryptor = Encryption(
            self.object.secret_key, self.object.get_salt(), self.object.public_key)
        repairer = Utf8Repairer()
        try:
            with unzipped_file.open(file_name) as data_file:
                encrypted_data = encryptor.encrypt_stream(
                    self.read_json_array_chunks(data_file, repairer))
        except (ValueError, zipfile.BadZipFile) as e:
            raise InvalidDonationError(
                f'Donated data in "{file_name}" could not be read. {e}')

        if repairer.lossy:
            msg = ('Data Donation Processing Exception: Donated data in '
                   f'"{file_name}" contained invalid UTF-8 data. The invalid '
                   'parts were replaced with the replacement character '
                   '(U+FFFD) and the donation was stored nonetheless.')
            log_server_exception(self.object, msg)
        return encrypted_data

    @staticmethod
    def read_json_array_chunks(data_file, repairer=None):
        """
        Yields the content of a file in chunks of valid UTF-8 and raises a
        ValueError, if the content is not enclosed in square brackets.

        Content that is not valid UTF-8 is repaired instead of being rejected
        (see Utf8Repairer): Characters that were sent as separately encoded
        surrogates are restored and other invalid bytes are replaced.

        The content is not parsed. Whether it is a valid JSON array is
        therefore only verified superficially.
        """
        if repairer is None:
            repairer = Utf8Repairer()

        first_byte = last_byte = b''
        while True:
            data = data_file.read(ENCRYPTION_CHUNK_SIZE)
            # The final call returns what the repairer may still hold back.
            chunk = repairer.decode(data, final=not data).encode('utf-8')
            if chunk:
                first_byte = first_byte or chunk[:1]
                last_byte = chunk[-1:]
                yield chunk
            if not data:
                break

        if first_byte != b'[' or last_byte != b']':
            raise ValueError('Expected a JSON array.')


class QuestionnaireView(ParticipationFlowBaseView):
    template_name = 'ddm_participation/questionnaire.html'
    step_name = 'ddm_participation:questionnaire'

    def setup(self, request, *args, **kwargs):
        """ Reset extra_scripts """
        super().setup(request, *args, **kwargs)
        self.extra_scripts = []

    def get(self, request, *args, **kwargs):
        """
        Skip questionnaire if no questions are defined and redirect to next step.
        Otherwise, render questionnaire.
        """
        # Check if project is active.
        if not self.object.active:
            return redirect(
                'ddm_participation:project_inactive', slug=self.object.slug)

        # Redirect to previous step if necessary.
        if not self.steps[self.current_step] == self.step_name:
            return redirect(self.steps[self.current_step], slug=self.object.slug)

        context = self.get_context_data(object=self.object)
        if not len(context['q_config']) > 2:
            self.set_step_completed()
            return redirect(self.steps[self.current_step + 1],
                            slug=self.object.slug)
        else:
            return self.render_to_response(context)

    def get_extra_variables(self):
        """
        Returns a dictionary holding variable_name: participant_value pairs to
        be sent to the questionnaire app. This is needed to evaluate filter
        conditions.
        """
        variables = {}
        variables.update(get_url_parameters(self.object, self.participant))
        variables.update(get_participant_variables(self.participant))
        variables.update(get_donation_variables(self.participant))
        return variables

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        question_config = create_questionnaire_config(self.object, self.participant)
        context['q_config'] = json.dumps(question_config)
        filter_config = create_filter_config(self.object)
        context['filter_config'] = json.dumps(filter_config)
        context['extra_scripts'] = set(self.extra_scripts)
        context['extra_variables'] = json.dumps(self.get_extra_variables())
        return context

    def post(self, request, *args, **kwargs):
        super().post(request, **kwargs)
        self.process_response(request.POST)
        return redirect(self.steps[self.current_step + 1], slug=self.object.slug)

    def process_response(self, response):
        try:
            post_data = json.loads(response['post_data'])
        except MultiValueDictKeyError:
            msg = ('Questionnaire Post Exception: POST did not contain '
                   'expected key "post_data".')
            log_server_exception(self.object, msg)
            return
        responses = post_data.get('responses', None)
        questionnaire_config = post_data.get('questionnaire_config', None)
        save_questionnaire_response_to_db(responses, self.object, self.participant, questionnaire_config)
        return


class DebriefingView(ParticipationFlowBaseView):
    template_name = 'ddm_participation/debriefing.html'
    step_name = 'ddm_participation:debriefing'

    def get_context_data(self, **kwargs):
        """ Inject url parameters in redirect target. """
        context = super().get_context_data(**kwargs)

        template_context = self.participant.get_context_data()
        template_context.update({'project_id': self.object.url_id})
        context['debriefing'] = render_user_content(self.object.debriefing_text, template_context)

        if self.object.redirect_enabled:
            context['redirect_target'] = render_user_content(self.object.redirect_target, template_context)
        else:
            context['redirect_target'] = None
        return context

    def extra_before_render(self, request):
        """Set step to completed and update participant information."""
        if not self.participant.completed:
            self.participant.end_time = timezone.now()
            self.participant.completed = True
            self.participant.save()
        return


class ContinuationView(DetailView):
    """
    Enables the continuation of the study at a later stage.
    Retrieves the session for a participant id passed as a URL parameter (?p=)
    and redirects to the last initiated stage of the study by the given
    participant.
    """
    model = DonationProject
    context_object_name = 'project'
    template_name = 'ddm_participation/continuation_not_found.html'

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = super().get_context_data(**kwargs)
        participant_id = request.GET.get('p', None)
        try:
            participant = Participant.objects.get(external_id=participant_id)
        except Participant.DoesNotExist:
            # render continuation failed view with option to start new
            return self.render_to_response(context)

        self.initialize_session(request, participant.pk)
        return redirect(ParticipationFlowBaseView.steps[0], slug=self.object.slug)

    def initialize_session(self, request, participant_id):
        request.session[f'project-{self.object.pk}'] = {
            'participant_id': participant_id
        }
        request.session.modified = True
        return


class ProjectInactiveView(TemplateView):
    template_name = 'ddm_participation/project_inactive.html'
