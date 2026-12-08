import json
import reversion
import time_machine
from datetime import datetime
from http import HTTPStatus
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.test import Client
from django.urls import reverse
from unittest.mock import patch
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from mixer.backend.django import mixer

from configdb.hardware.models import (Site, Instrument, Enclosure, Telescope, Camera, CameraType, InstrumentType,
                     GenericMode, GenericModeGroup, ModeType, OpticalElement, OpticalElementGroup,
                     ConfigurationType, ConfigurationTypeProperties, InstrumentCategory,
                     CalibrationSchedule, CalibrationTarget)
from configdb.hardware.serializers import (GenericModeSerializer, InstrumentTypeSerializer,
                                           CalibrationScheduleSerializer, CalibrationTargetSerializer)
from configdb.hardware.heroic import heroic_instrument_id


class BaseHardwareTest(TestCase):
    def setUp(self):
        User.objects.create_user('tst_user', password='tst_pass')
        self.client = Client()

        self.site = mixer.blend(Site, code='tst')
        self.enclosure = mixer.blend(Enclosure, site=self.site, code='doma')
        self.telescope = mixer.blend(Telescope, enclosure=self.enclosure, code='1m0a', active=True)
        self.camera_type = mixer.blend(CameraType)
        self.instrument_type = mixer.blend(InstrumentType)
        self.camera_type.save()
        self.camera = mixer.blend(Camera, camera_type=self.camera_type)
        self.instrument = mixer.blend(Instrument, autoguider_camera=self.camera, telescope=self.telescope,
                                      instrument_type=self.instrument_type, science_cameras=[self.camera],
                                      state=Instrument.SCHEDULABLE, code='myInst01')


class SimpleHardwareTest(BaseHardwareTest):
    def setUp(self):
        super().setUp()
        # Set instrument to initially be disabled
        self.instrument.state = Instrument.DISABLED
        self.instrument.save()

    def test_homepage(self):
        response = self.client.get('/')
        self.assertContains(response, 'ConfigDB3', status_code=200)

    def test_write_site(self):
        site = {'name': 'Test Site', 'code': 'tss', 'active': True, 'timezone': -7, 'lat': 33.33, 'long': 22.22,
                'elevation': 1236, 'tz': 'US/Mountain', 'restart': '19:00:00'}
        self.client.login(username='tst_user', password='tst_pass')
        self.client.post('/sites/', site)

        saved_site = Site.objects.get(code=site['code'])
        self.assertEqual(saved_site.name, site['name'])

    def test_write_instrument_type(self):
        good_instrument_type = {'name': 'Instrument Type', 'code': 'inst1'}
        self.client.login(username='tst_user', password='tst_pass')
        result = self.client.post('/instrumenttypes/', good_instrument_type)
        self.assertEqual(result.status_code, 201)
        saved_instrument_type = InstrumentType.objects.get(code=good_instrument_type['code'])
        self.assertEqual(saved_instrument_type.name, good_instrument_type['name'])

    def test_write_instrument(self):
        instrument = {
            'code': 'TST-INST-01', 'state': 'DISABLED',
            'science_cameras_ids': [self.camera.pk], 'autoguider_camera_id': self.camera.pk,
            'telescope_id': self.telescope.pk, 'instrument_type_id': self.instrument_type.pk
        }
        self.client.login(username='tst_user', password='tst_pass')
        self.client.post('/instruments/', instrument)

        saved_instrument = Instrument.objects.get(code=instrument['code'])
        self.assertEqual(saved_instrument.science_cameras.all()[0].code, self.camera.code)
        self.assertEqual(saved_instrument.instrument_type.code, self.instrument_type.code)
        self.assertEqual(saved_instrument.telescope.code, self.telescope.code)

    def test_patch_instrument(self):
        self.assertEqual(self.instrument.state, Instrument.DISABLED)

        self.client.login(username='tst_user', password='tst_pass')
        self.client.patch('/instruments/{}/'.format(self.instrument.pk), json.dumps({'state': 'MANUAL'}),
                          content_type='application/json')
        self.instrument.refresh_from_db()
        self.assertEqual(self.instrument.state, Instrument.MANUAL)

    def test_patch_instrument_invalid_state_fails(self):
        self.assertEqual(self.instrument.state, Instrument.DISABLED)

        self.client.login(username='tst_user', password='tst_pass')
        response = self.client.patch('/instruments/{}/'.format(self.instrument.pk), json.dumps({'state': 'UNWELL'}),
                                     content_type='application/json')
        self.instrument.refresh_from_db()
        self.assertEqual(self.instrument.state, Instrument.DISABLED)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    def test_or_instrument_states(self):
        mixer.blend(Instrument, autoguider_camera=self.camera, telescope=self.telescope,
                                     instrument_type=self.instrument_type, science_cameras=[self.camera],
                                     state=Instrument.SCHEDULABLE)


        response = self.client.get('/instruments/', data={'state': ['DISABLED', 'SCHEDULABLE']}, content_type='application/x-www-form-urlencoded')
        self.assertEqual(len(response.json()['results']), 2)

        response = self.client.get('/instruments/', data={'state': 'DISABLED'}, content_type='application/x-www-form-urlencoded')
        self.assertEqual(len(response.json()['results']), 1)
        self.assertEqual(str(self.instrument), response.json()['results'][0]['__str__'])

        response = self.client.get('/instruments/', data={'state': 'SCHEDULABLE'}, content_type='application/x-www-form-urlencoded')
        self.assertEqual(len(response.json()['results']), 1)

        response = self.client.get('/instruments/', data={'state': 'MANUAL'}, content_type='application/x-www-form-urlencoded')
        self.assertEqual(len(response.json()['results']), 0)

    def test_reject_invalid_cerberus_schema_generic_mode(self):
        bad_generic_mode_data = {'name': 'Readout Mode', 'overhead': 10.0, 'code': 'readout_mode_1', 'validation_schema': {'test': 'invalid'}}
        gms = GenericModeSerializer(data=bad_generic_mode_data)
        self.assertFalse(gms.is_valid())
        self.assertIn('SchemaError', gms.errors.get('validation_schema')[0])

    def test_reject_invalid_cerberus_schema_instrument_type(self):
        bad_instrument_type = {'name': 'Instrument Type', 'code': 'inst1', 'validation_schema': {'test': 'invalid'}}
        its = InstrumentTypeSerializer(data=bad_instrument_type)
        self.assertFalse(its.is_valid())
        self.assertIn('SchemaError', its.errors.get('validation_schema')[0])

    def test_mode_group_str(self):
        mode_type = mixer.blend(ModeType, id='type1')
        self.assertEqual(str(mode_type), 'type1')
        mode1 = mixer.blend(GenericMode, code='mode1', name='MyMode')
        mode2 = mixer.blend(GenericMode, code='mode2')
        self.assertEqual(str(mode1), 'mode1: MyMode')
        mode_group = mixer.blend(GenericModeGroup, type=mode_type, modes=[mode1, mode2])
        self.assertEqual(str(mode_group), 'mode1,mode2')

    def test_optical_elements_str(self):
        oe1 = mixer.blend(OpticalElement, code='oe1')
        oe2 = mixer.blend(OpticalElement, code='oe2')
        self.assertEqual(str(oe1), 'oe1')
        oeg = mixer.blend(OpticalElementGroup, type='oeg_type', name='oeg_name', optical_elements=[oe1, oe2])
        self.assertEqual(str(oeg), 'oeg_name - oeg_type: oe1,oe2')


@override_settings(HEROIC_API_URL='http://fake', HEROIC_API_TOKEN='123fake', HEROIC_OBSERVATORY='tst')
@patch('configdb.hardware.heroic.send_to_heroic')
class TestHeroicUpdates(APITestCase):
    def setUp(self):
        super().setUp()
        self.site = mixer.blend(Site, code='tst')
        self.enclosure = mixer.blend(Enclosure, site=self.site, code='doma')
        self.telescope = mixer.blend(Telescope, enclosure=self.enclosure, code='1m0a', active=True)
        self.camera_type = mixer.blend(CameraType)
        self.instrument_type = mixer.blend(InstrumentType)
        self.camera_type.save()
        self.camera = mixer.blend(Camera, camera_type=self.camera_type)
        self.instrument = mixer.blend(Instrument, autoguider_camera=self.camera, telescope=self.telescope,
                                      instrument_type=self.instrument_type, science_cameras=[self.camera],
                                      state=Instrument.SCHEDULABLE, code='myInst01')
        self.user = mixer.blend(User)
        self.client.force_login(self.user)

    def test_update_instrument_state_calls_out_to_heroic(self, mock_send):
        instrument_update = {
            'state': Instrument.MANUAL
        }
        self.client.patch(
            reverse('instrument-detail', args=(self.instrument.id,)),
            data=instrument_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'UNAVAILABLE',
            'optical_element_groups': {},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    @override_settings(HEROIC_EXCLUDE_SITES=['tst'])
    def test_update_instrument_state_on_excluded_site_does_not_call_out_to_heroic(self, mock_send):
        instrument_update = {
            'state': Instrument.MANUAL
        }
        self.client.patch(
            reverse('instrument-detail', args=(self.instrument.id,)),
            data=instrument_update, format='json'
        )
        mock_send.assert_not_called()

    @override_settings(HEROIC_EXCLUDE_TELESCOPES=['tst.doma.1m0a'])
    def test_update_instrument_state_on_excluded_telescope_does_not_call_out_to_heroic(self, mock_send):
        instrument_update = {
            'state': Instrument.MANUAL
        }
        self.client.patch(
            reverse('instrument-detail', args=(self.instrument.id,)),
            data=instrument_update, format='json'
        )
        mock_send.assert_not_called()

    def test_update_instrument_cameras_calls_out_to_heroic(self, mock_send):
        optical_element = mixer.blend(OpticalElement, name='myOE', code='myoe1', schedulable=True)
        optical_element_group = mixer.blend(OpticalElementGroup, optical_elements=[optical_element], type='filters')
        camera2 = mixer.blend(Camera, camera_type=self.camera_type, optical_element_groups=[optical_element_group])
        instrument_update = {
            'science_cameras_ids': [camera2.id]
        }
        self.client.patch(
            reverse('instrument-detail', args=(self.instrument.id,)),
            data=instrument_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {'filters': {'options': [{'id': 'myoe1', 'name': 'myOE', 'schedulable': True}]}},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_cameras_optical_element_group_calls_out_to_heroic(self, mock_send):
        optical_element = mixer.blend(OpticalElement, name='myOE', code='myoe1', schedulable=True)
        optical_element_group = mixer.blend(OpticalElementGroup, optical_elements=[optical_element], type='filters')
        camera_update = {
            'optical_element_group_ids': [optical_element_group.id]
        }
        self.client.patch(
            reverse('camera-detail', args=(self.camera.id,)),
            data=camera_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {'filters': {'options': [{'id': 'myoe1', 'name': 'myOE', 'schedulable': True}]}},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_optical_element_of_group_calls_out_to_heroic(self, mock_send):
        optical_element = mixer.blend(OpticalElement, name='myOE', code='myoe1', schedulable=True)
        optical_element_group = mixer.blend(OpticalElementGroup, optical_elements=[optical_element], type='filters')
        self.camera.optical_element_groups.add(optical_element_group)
        self.camera.save()
        optical_element2 = mixer.blend(OpticalElement, name='myOE2', code='myoe2', schedulable=True)
        oeg_update = {
            'optical_element_ids': [optical_element2.id],
            'optical_elements': [{'code': optical_element2.code}]
        }
        self.client.patch(
            reverse('opticalelementgroup-detail', args=(optical_element_group.id,)),
            data=oeg_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {'filters': {'options': [{'id': 'myoe2', 'name': 'myOE2', 'schedulable': True}]}},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_optical_element_alt_of_group_calls_out_to_heroic(self, mock_send):
        optical_element = mixer.blend(OpticalElement, name='myOE', code='myoe1', schedulable=True)
        optical_element_group = mixer.blend(OpticalElementGroup, optical_elements=[optical_element], type='filters')
        self.camera.optical_element_groups.add(optical_element_group)
        self.camera.save()
        optical_element2 = mixer.blend(OpticalElement, name='myOE2', code='myoe2', schedulable=True)
        oeg_update = {
            'optical_elements': [{'code': optical_element2.code}]
        }
        self.client.patch(
            reverse('opticalelementgroup-detail', args=(optical_element_group.id,)),
            data=oeg_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {'filters': {'options': [{'id': 'myoe2', 'name': 'myOE2', 'schedulable': True}]}},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_optical_element_calls_out_to_heroic(self, mock_send):
        optical_element = mixer.blend(OpticalElement, name='myOE', code='myoe1', schedulable=True)
        optical_element_group = mixer.blend(OpticalElementGroup, optical_elements=[optical_element], type='filters')
        self.camera.optical_element_groups.add(optical_element_group)
        self.camera.save()
        oe_update = {
            'name': 'myNewOeName',
            'schedulable': False
        }
        self.client.patch(
            reverse('opticalelement-detail', args=(optical_element.id,)),
            data=oe_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {'filters': {'options': [{'id': 'myoe1', 'name': 'myNewOeName', 'schedulable': False}]}},
            'operation_modes': {}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_create_generic_mode_group_of_instrument_type_calls_out_to_heroic(self, mock_send):
        generic_mode1 = {'name': 'testMode1', 'code': 'tM1', 'schedulable': True}
        generic_mode_group = {'type': 'readout', 'instrument_type': self.instrument_type.id,
                              'modes': [generic_mode1]}
        self.client.post(reverse('genericmodegroup-list'), data=generic_mode_group, format='json')
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {},
            'operation_modes': {'readout': {'options': [{'id': 'tM1', 'name': 'testMode1', 'schedulable': True}]}}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_generic_mode_group_calls_out_to_heroic(self, mock_send):
        readout_mode = mixer.blend(ModeType, id='readout')
        generic_mode1 = mixer.blend(GenericMode, name='testMode1', code='tM1', schedulable=True)
        generic_mode_group = mixer.blend(GenericModeGroup, type=readout_mode, instrument_type=self.instrument_type, modes=[generic_mode1])
        generic_mode2 = mixer.blend(GenericMode, name='testMode2', code='tM2', schedulable=True)
        gmg_update = {
            'mode_ids': [generic_mode2.id]
        }
        self.client.patch(
            reverse('genericmodegroup-detail', args=(generic_mode_group.id,)),
            data=gmg_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {},
            'operation_modes': {'readout': {'options': [{'id': 'tM2', 'name': 'testMode2', 'schedulable': True}]}}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_generic_mode_group_alt_calls_out_to_heroic(self, mock_send):
        readout_mode = mixer.blend(ModeType, id='readout')
        generic_mode1 = mixer.blend(GenericMode, name='testMode1', code='tM1', schedulable=True)
        generic_mode_group = mixer.blend(GenericModeGroup, type=readout_mode, instrument_type=self.instrument_type, modes=[generic_mode1])
        generic_mode2 = mixer.blend(GenericMode, name='testMode2', code='tM2', schedulable=True)
        gmg_update = {
            'modes': [{'code': generic_mode2.code}]
        }
        self.client.patch(
            reverse('genericmodegroup-detail', args=(generic_mode_group.id,)),
            data=gmg_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {},
            'operation_modes': {'readout': {'options': [{'id': 'tM2', 'name': 'testMode2', 'schedulable': True}]}}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)

    def test_update_generic_mode_calls_out_to_heroic(self, mock_send):
        readout_mode = mixer.blend(ModeType, id='readout')
        generic_mode = mixer.blend(GenericMode, name='testMode1', code='tM1', schedulable=True)
        mixer.blend(GenericModeGroup, type=readout_mode, instrument_type=self.instrument_type, modes=[generic_mode])
        gm_update = {
            'name': 'testModeNewName',
            'schedulable': False
        }
        self.client.patch(
            reverse('genericmode-detail', args=(generic_mode.id,)),
            data=gm_update, format='json'
        )
        expected_capabilities = {
            'instrument': heroic_instrument_id(self.instrument),
            'status': 'SCHEDULABLE',
            'optical_element_groups': {},
            'operation_modes': {'readout': {'options': [{'id': 'tM1', 'name': 'testModeNewName', 'schedulable': False}]}}
        }
        mock_send.assert_called_with('instrument-capabilities/', expected_capabilities)


class TestCreationThroughAPI(APITestCase):
    def setUp(self):
        super().setUp()
        self.user = mixer.blend(User)
        self.client.force_login(self.user)

    def test_create_optical_element(self):
        optical_element = {'code': 'Ha', 'name': 'H-Alpha', 'schedulable': True}
        response = self.client.post(reverse('opticalelement-list'), data=optical_element)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(OpticalElement.objects.all().count(), 1)
        oe = OpticalElement.objects.first()
        self.assertEqual(oe.code, optical_element['code'])
        self.assertEqual(oe.name, optical_element['name'])
        self.assertEqual(oe.schedulable, optical_element['schedulable'])
        # Try to create the same optical element again and it will fail since code isn't unique
        response = self.client.post(reverse('opticalelement-list'), data=optical_element)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    def test_create_optical_element_group(self):
        # Create an optical element group with 2 optical elements
        optical_element1 = {'code': 'Ha', 'name': 'H-Alpha', 'schedulable': True}
        optical_element2 = {'code': 'r', 'name': 'Red', 'schedulable': True}
        optical_element_group = {'name': 'myGroup', 'type': 'filters',
                                 'optical_elements': [optical_element1, optical_element2]}
        response = self.client.post(reverse('opticalelementgroup-list'),
                                    data=optical_element_group, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(OpticalElement.objects.all().count(), 2)
        self.assertEqual(OpticalElementGroup.objects.all().count(), 1)
        oeg = OpticalElementGroup.objects.first()
        self.assertEqual(oeg.default, None)
        self.assertEqual(oeg.name, optical_element_group['name'])
        self.assertEqual(oeg.optical_elements.first().code, optical_element1['code'])
        self.assertEqual(oeg.optical_elements.last().code, optical_element2['code'])

        # Now update the default value
        default = {'default': optical_element2['code']}
        response = self.client.patch(reverse('opticalelementgroup-detail', args=(oeg.id,)), data=default)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        oeg.refresh_from_db()
        self.assertEqual(oeg.default.code, optical_element2['code'])

        # Now create another optical element group re-using the same two optical elements
        optical_element_group2 = {'name': 'secondGroup', 'type': 'filters',
                                  'optical_elements': [optical_element1, optical_element2]}
        response = self.client.post(reverse('opticalelementgroup-list'),
                                    data=optical_element_group2, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        # See that there are still only 2 optical elements in the db
        self.assertEqual(OpticalElement.objects.all().count(), 2)
        self.assertEqual(OpticalElementGroup.objects.all().count(), 2)

    def test_create_optical_element_group_from_existing_optical_elements(self):
        # Create an optical element group with 2 optical elements
        optical_element1 = mixer.blend(OpticalElement)
        optical_element2 = mixer.blend(OpticalElement)
        optical_element_group = {'name': 'myGroup', 'type': 'filters', 'default': optical_element1.code,
                                 'optical_element_ids': [optical_element1.id, optical_element2.id]}
        response = self.client.post(reverse('opticalelementgroup-list'),
                                    data=optical_element_group, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(OpticalElement.objects.all().count(), 2)
        self.assertEqual(OpticalElementGroup.objects.all().count(), 1)
        oeg = OpticalElementGroup.objects.first()
        self.assertEqual(oeg.default.code, optical_element1.code)
        self.assertEqual(oeg.name, optical_element_group['name'])
        self.assertEqual(oeg.optical_elements.first().code, optical_element1.code)
        self.assertEqual(oeg.optical_elements.last().code, optical_element2.code)

    def test_default_mode_types_exist(self):
        response = self.client.get(reverse('modetype-list'))
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()['count'], 5)
        self.assertContains(response, 'readout')
        self.assertContains(response, 'guiding')
        self.assertContains(response, 'acquisition')
        self.assertContains(response, 'exposure')
        self.assertContains(response, 'rotator')

    def test_create_mode_type(self):
        mode_type = {'id': 'newMode'}
        response = self.client.post(reverse('modetype-list'), data=mode_type, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(response.json()['id'], mode_type['id'])
        self.assertEqual(ModeType.objects.all().count(), 6)

    def test_create_generic_mode(self):
        generic_mode = {'name': 'testMode', 'code': 'tM', 'schedulable': True, 'overhead': 45.0,
                        'validation_schema': {}}
        response = self.client.post(reverse('genericmode-list'), data=generic_mode, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(GenericMode.objects.all().count(), 1)
        self.assertEqual(response.json()['code'], generic_mode['code'])
        self.assertEqual(response.json()['overhead'], generic_mode['overhead'])
        self.assertEqual(response.json()['name'], generic_mode['name'])
        self.assertEqual(response.json()['schedulable'], generic_mode['schedulable'])

    def test_create_generic_mode_group(self):
        instrument_type = mixer.blend(InstrumentType)
        generic_mode1 = {'name': 'testMode', 'code': 'tM'}
        generic_mode2 = {'name': 'testMode2', 'code': 'tM2'}
        generic_mode_group = {'type': 'readout', 'instrument_type': instrument_type.id,
                              'modes': [generic_mode1, generic_mode2]}
        response = self.client.post(reverse('genericmodegroup-list'), data=generic_mode_group, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(GenericMode.objects.all().count(), 2)
        self.assertEqual(GenericModeGroup.objects.all().count(), 1)
        gmg = GenericModeGroup.objects.first()
        self.assertEqual(gmg.default, None)
        self.assertEqual(gmg.type.id, generic_mode_group['type'])
        self.assertEqual(gmg.instrument_type.code, instrument_type.code)
        self.assertEqual(gmg.modes.first().code, generic_mode1['code'])
        self.assertEqual(gmg.modes.last().code, generic_mode2['code'])
        # Now update the default value
        default = {'default': generic_mode2['code']}
        response = self.client.patch(reverse('genericmodegroup-detail', args=(gmg.id,)), data=default)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        gmg.refresh_from_db()
        self.assertEqual(gmg.default.code, generic_mode2['code'])

        # Now create another optical element group re-using the same two optical elements
        instrument_type2 = mixer.blend(InstrumentType)
        generic_mode_group2 = {'type': 'readout', 'instrument_type': instrument_type2.id,
                               'modes': [generic_mode1, generic_mode2]}
        response = self.client.post(reverse('genericmodegroup-list'), data=generic_mode_group2, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        # See that there are still only 2 generic modes in the db
        self.assertEqual(GenericMode.objects.all().count(), 2)
        self.assertEqual(GenericModeGroup.objects.all().count(), 2)

    def test_create_generic_mode_group_from_existing_modes(self):
        instrument_type = mixer.blend(InstrumentType)
        mode1 = mixer.blend(GenericMode)
        mode2 = mixer.blend(GenericMode)
        # Since the modes are existing, we can set the default in the initial creation
        generic_mode_group = {'type': 'readout', 'instrument_type': instrument_type.id,
                              'mode_ids': [mode1.id, mode2.id], 'default': mode1.code}
        response = self.client.post(reverse('genericmodegroup-list'), data=generic_mode_group, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(GenericMode.objects.all().count(), 2)
        self.assertEqual(GenericModeGroup.objects.all().count(), 1)
        gmg = GenericModeGroup.objects.first()
        self.assertEqual(gmg.default.code, mode1.code)
        self.assertEqual(gmg.type.id, generic_mode_group['type'])
        self.assertEqual(gmg.instrument_type.code, instrument_type.code)
        self.assertEqual(gmg.modes.first().code, mode1.code)
        self.assertEqual(gmg.modes.last().code, mode2.code)

    def test_create_configuration_type(self):
        configuration_type = {'name': 'Repeat Exposure', 'code': 'REPEAT_EXPOSE'}
        response = self.client.post(reverse('configurationtype-list'), data=configuration_type)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(ConfigurationType.objects.all().count(), 1)
        self.assertEqual(response.json()['code'], configuration_type['code'])

    def test_create_configuration_type_must_have_unique_code(self):
        config_type = mixer.blend(ConfigurationType)
        configuration_type = {'name': 'Repeat Exposure', 'code': config_type.code}
        response = self.client.post(reverse('configurationtype-list'), data=configuration_type)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn('configuration type with this code already exists.', response.json()['code'])

    def test_create_configuration_type_properties(self):
        config_type = mixer.blend(ConfigurationType)
        inst_type = mixer.blend(InstrumentType)
        configuration_type_properties = {
            'configuration_type': config_type.code, 'instrument_type': inst_type.id,
            'config_change_overhead': 33.3, 'schedulable': False
        }
        response = self.client.post(reverse('configurationtypeproperties-list'), data=configuration_type_properties, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(ConfigurationTypeProperties.objects.all().count(), 1)
        self.assertEqual(response.json()['configuration_type'], config_type.code)
        self.assertEqual(response.json()['instrument_type'], inst_type.id)
        self.assertEqual(response.json()['config_change_overhead'], 33.3)

    def test_create_configuration_type_properties_must_be_unique(self):
        config_type = mixer.blend(ConfigurationType)
        inst_type = mixer.blend(InstrumentType)
        mixer.blend(ConfigurationTypeProperties, configuration_type=config_type, instrument_type=inst_type)
        configuration_type_properties = {
            'configuration_type': config_type.code, 'instrument_type': inst_type.id,
            'config_change_overhead': 33.3, 'schedulable': False
        }
        response = self.client.post(reverse('configurationtypeproperties-list'), data=configuration_type_properties, format='json')
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn('The fields instrument_type, configuration_type must make a unique set', response.json()['non_field_errors'][0])

    def test_create_instrument_category(self):
        instrument_category = {'code': 'IMAGE'}
        response = self.client.post(reverse('instrumentcategory-list'), data=instrument_category)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(InstrumentCategory.objects.all().count(), 1)
        self.assertEqual(response.json()['code'], instrument_category['code'])

    def test_create_instrument_category_must_have_unique_code(self):
        inst_category = mixer.blend(InstrumentCategory)
        instrument_category = {'code': inst_category.code}
        response = self.client.post(reverse('instrumentcategory-list'), data=instrument_category)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn('instrument category with this code already exists.', response.json()['code'])

    def test_create_simple_instrument_type(self):
        inst_category = mixer.blend(InstrumentCategory)
        instrument_type = {
            'name': 'MyTestInstrumentType',
            'code': 'test01',
            'instrument_category': inst_category.code
        }
        response = self.client.post(reverse('instrumenttype-list'), data=instrument_type)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(InstrumentType.objects.all().count(), 1)
        self.assertEqual(response.json()['code'], instrument_type['code'])

    def test_create_instrument_type_with_configuration_types(self):
        inst_category = mixer.blend(InstrumentCategory)
        config_type1 = mixer.blend(ConfigurationType)
        config_type2 = mixer.blend(ConfigurationType)

        instrument_type = {
            'name': 'MyTestInstrumentType',
            'code': 'test01',
            'instrument_category': inst_category.code,
            'configuration_types': [
                {'configuration_type': config_type1.code, 'schedulable': True, 'config_change_overhead': 45.0},
                {'configuration_type': config_type2.code, 'schedulable': True, 'config_change_overhead': 5.0},
            ]
        }
        response = self.client.post(reverse('instrumenttype-list'), data=instrument_type, format='json')
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(InstrumentType.objects.all().count(), 1)
        self.assertEqual(ConfigurationTypeProperties.objects.all().count(), 2)
        self.assertEqual(response.json()['code'], instrument_type['code'])
        self.assertEqual(response.json()['instrument_category'], inst_category.code)
        self.assertEqual(response.json()['configuration_types'][1]['code'], config_type2.code)
        self.assertEqual(response.json()['configuration_types'][1]['config_change_overhead'], 5.0)

    def test_patch_instrument_type(self):
        inst_category1 = mixer.blend(InstrumentCategory)
        inst_category2 = mixer.blend(InstrumentCategory)
        config_type1 = mixer.blend(ConfigurationType)
        config_type2 = mixer.blend(ConfigurationType)
        instrument_type = mixer.blend(InstrumentType, instrument_category=inst_category1)
        mixer.blend(ConfigurationTypeProperties, configuration_type=config_type1, instrument_type=instrument_type)
        updates = {
            'name': 'MyInstType',
            'observation_front_padding': 12.3,
            'instrument_category': inst_category2.code,
            'allow_self_guiding': False,
            'configuration_types': [{'configuration_type': config_type2.code, 'config_change_overhead': 6.6}]
        }
        response = self.client.patch(reverse('instrumenttype-detail', args=(instrument_type.id,)), data=updates, format='json')
        self.assertEqual(response.status_code, HTTPStatus.OK)
        it = InstrumentType.objects.first()
        self.assertEqual(it.name, updates['name'])
        self.assertEqual(it.instrument_category.code, inst_category2.code)
        self.assertEqual(it.observation_front_padding, updates['observation_front_padding'])
        self.assertEqual(it.configuration_types.first().code, config_type2.code)
        self.assertEqual(response.json()['configuration_types'][0]['config_change_overhead'], 6.6)


class TestAvailabilityHistory(BaseHardwareTest):
    def setUp(self):
        super().setUp()
        # Now setup the initial reversion Versions for the availability history test
        with time_machine.travel("2023-01-01 00:00:00"):
            with reversion.create_revision():
                self.instrument.save()
            with reversion.create_revision():
                self.telescope.save()

    def _update_instrument_revision(self, instrument, state, modified):
        with time_machine.travel(modified):
            with reversion.create_revision():
                instrument.state = state
                instrument.save()

    def _update_telescope_revision(self, telescope, active, modified):
        with time_machine.travel(modified):
            with reversion.create_revision():
                telescope.active = active
                telescope.save()

    def test_requires_instrument_or_telescope_defined(self):
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?telescope_id={self.telescope.code}&site_id={self.site.code}')
        self.assertContains(response, 'Must supply either instrument_id or site_id, enclosure_id, and telescope_id in params', status_code=400)

    def test_requires_instrument_to_exist(self):
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + '?instrument_id=FakeInst')
        self.assertContains(response, 'No instrument found with code FakeInst', status_code=404)

    def test_requires_telescope_to_exist(self):
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?telescope_id=FakeCode&site_id={self.site.code}&enclosure_id={self.enclosure.code}')
        self.assertContains(response, f'No telescope found with code {self.site.code}.{self.enclosure.code}.FakeCode', status_code=404)

    def test_requires_date_params_be_parseable(self):
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?instrument_id={self.instrument.code}&start=notadate')
        self.assertContains(response, 'The format used for the start/end parameters is not parseable', status_code=400)

    def test_instrument_availability_history(self):
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-02-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-03-01 00:00:00")
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?instrument_id={self.instrument.code}')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 3, 1).isoformat(), 'end': datetime(2024, 1, 1).isoformat()},
            {'start': datetime(2023, 1, 1).isoformat(), 'end': datetime(2023, 2, 1).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)

    def test_instrument_availability_history_caps_start(self):
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-02-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-03-01 00:00:00")
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?instrument_id={self.instrument.code}&start=2023-04-01')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 3, 1).isoformat(), 'end': datetime(2024, 1, 1).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)

    def test_instrument_availability_history_caps_start_end(self):
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-02-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-03-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-04-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-05-01 00:00:00")
        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?instrument_id={self.instrument.code}&start=2023-03-10&end=2023-04-10')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 3, 1).isoformat(), 'end': datetime(2023, 4, 1).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)

    def test_telescope_availability_history(self):
        self._update_telescope_revision(self.telescope, False, "2023-02-10 00:00:00")
        self._update_telescope_revision(self.telescope, True, "2023-03-10 00:00:00")

        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?telescope_id={self.telescope.code}&site_id={self.site.code}&enclosure_id={self.enclosure.code}')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 3, 10).isoformat(), 'end': datetime(2024, 1, 1).isoformat()},
            {'start': datetime(2023, 1, 1).isoformat(), 'end': datetime(2023, 2, 10).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)

    def test_telescope_and_instrument_availability_history(self):
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-02-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-03-01 00:00:00")
        self._update_telescope_revision(self.telescope, False, "2023-02-10 00:00:00")
        self._update_telescope_revision(self.telescope, True, "2023-03-10 00:00:00")

        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?telescope_id={self.telescope.code}&site_id={self.site.code}&enclosure_id={self.enclosure.code}')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 3, 10).isoformat(), 'end': datetime(2024, 1, 1).isoformat()},
            {'start': datetime(2023, 1, 1).isoformat(), 'end': datetime(2023, 2, 1).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)

    def test_multiple_instrument_availability_history(self):
        # Add a second instrument on the telescope that is always available and see that the telescope shows always available
        instrument_2 = mixer.blend(Instrument, autoguider_camera=self.camera, telescope=self.telescope,
                                   instrument_type=self.instrument_type, science_cameras=[self.camera],
                                   state=Instrument.SCHEDULABLE, code='myInst02')
        with time_machine.travel("2023-01-01 00:00:00"):
            with reversion.create_revision():
                instrument_2.save()
        self._update_instrument_revision(self.instrument, Instrument.MANUAL, "2023-02-01 00:00:00")
        self._update_instrument_revision(self.instrument, Instrument.SCHEDULABLE, "2023-03-01 00:00:00")

        with time_machine.travel("2024-01-01 00:00:00"):
            response = self.client.get(reverse('availability') + f'?telescope_id={self.telescope.code}&site_id={self.site.code}&enclosure_id={self.enclosure.code}')
        expected_intervals = {'availability_intervals': [
            {'start': datetime(2023, 1, 1).isoformat(), 'end': datetime(2024, 1, 1).isoformat()}]}
        self.assertEqual(response.json(), expected_intervals)



class CalibrationScheduleResolutionTest(BaseHardwareTest):
    """
    Most specific location first, with an instrument type as the tie-breaker.

    Locations rank instrument, telescope, site, then network.
    """

    def setUp(self):
        super().setUp()
        self.bias = mixer.blend(ConfigurationType, code='BIAS')

    def _schedule(self, **kwargs):
        kwargs.setdefault('configuration_type', self.bias)
        for field in CalibrationSchedule.SCOPE_FIELDS:
            kwargs.setdefault(field, None)
        return mixer.blend(CalibrationSchedule, **kwargs)

    def _effective(self, **kwargs):
        return CalibrationSchedule.effective(self.instrument, self.bias, **kwargs)

    def test_no_rows_returns_none(self):
        self.assertIsNone(self._effective())

    def test_network_default_applies_when_nothing_more_specific(self):
        row = self._schedule(sun_alt_start=-6.0)
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias), [row])

    def test_deeper_location_wins(self):
        self._schedule(site=self.site, sun_alt_start=-6.0)
        by_telescope = self._schedule(telescope=self.telescope, sun_alt_start=-9.0)
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias)[0], by_telescope)
        self.assertEqual(self._effective()['sun_alt_start'], -9.0)

    def test_any_location_beats_an_instrument_type_alone(self):
        by_type = self._schedule(instrument_type=self.instrument_type, sun_alt_start=-9.0)
        by_site = self._schedule(site=self.site, sun_alt_start=-6.0)
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias), [by_site, by_type])

    def test_blank_values_inherit_from_the_next_level_out(self):
        self._schedule(instrument_type=self.instrument_type, sun_alt_start=-6.0, sun_alt_end=-12.0)
        self._schedule(instrument=self.instrument, sun_alt_start=None, sun_alt_end=-10.0)
        settings = self._effective()
        self.assertEqual(settings['sun_alt_end'], -10.0)          # from the instrument row
        self.assertEqual(settings['sun_alt_start'], -6.0)         # inherited

    def test_rows_for_other_hardware_do_not_match(self):
        self._schedule(site=mixer.blend(Site, code='oth'))
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias), [])

    def test_a_disabled_row_yields_nothing(self):
        self._schedule(instrument_type=self.instrument_type, enabled=False)
        self.assertIsNone(self._effective())

    def test_a_site_row_switches_off_an_instrument_type_default(self):
        """Stopping a calibration at one site must beat a network-wide instrument type row."""
        self._schedule(instrument_type=self.instrument_type, enabled=True, sun_alt_start=-6.0)
        self._schedule(site=self.site, enabled=False)
        self.assertIsNone(self._effective())

    def test_instrument_type_qualifies_a_location_rather_than_competing_with_it(self):
        broad = self._schedule(site=self.site, sun_alt_start=-6.0)
        narrow = self._schedule(site=self.site, instrument_type=self.instrument_type, sun_alt_start=-9.0)
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias), [narrow, broad])

    def test_a_narrow_enabled_row_switches_on_a_broader_disabled_one(self):
        self._schedule(site=self.site, enabled=False)
        self._schedule(instrument=self.instrument, enabled=True, sun_alt_start=-6.0)
        self.assertEqual(self._effective()['sun_alt_start'], -6.0)

    def test_twilight_specific_row_beats_both_at_the_same_scope(self):
        both = self._schedule(instrument_type=self.instrument_type, when=CalibrationSchedule.BOTH)
        evening = self._schedule(instrument_type=self.instrument_type, when=CalibrationSchedule.EVENING)
        evening_rows = CalibrationSchedule.matching(self.instrument, self.bias,
                                                    when=CalibrationSchedule.EVENING)
        morning_rows = CalibrationSchedule.matching(self.instrument, self.bias,
                                                    when=CalibrationSchedule.MORNING)
        self.assertEqual(evening_rows, [evening, both])
        self.assertEqual(morning_rows, [both])

    def test_a_night_row_and_a_both_row_do_not_cover_each_other(self):
        both = self._schedule(instrument_type=self.instrument_type, when=CalibrationSchedule.BOTH)
        night = self._schedule(instrument_type=self.instrument_type, when=CalibrationSchedule.NIGHT)
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias,
                                                      when=CalibrationSchedule.NIGHT), [night])
        self.assertEqual(CalibrationSchedule.matching(self.instrument, self.bias,
                                                      when=CalibrationSchedule.EVENING), [both])

    def test_window_shape_inherits_like_any_other_value(self):
        """A narrower row can cap the number of windows without restating the rest."""
        self._schedule(instrument_type=self.instrument_type, window_count=None,
                       window_length_minutes=60, sun_alt_start=-12.0)
        self._schedule(telescope=self.telescope, window_count=2,
                       window_length_minutes=None, sun_alt_start=None)
        got = self._effective()
        self.assertEqual(got['window_count'], 2)              # from the telescope row
        self.assertEqual(got['window_length_minutes'], 60)    # inherited
        self.assertEqual(got['sun_alt_start'], -12.0)         # inherited


class CalibrationScheduleValidationTest(BaseHardwareTest):
    def setUp(self):
        super().setUp()
        self.bias = mixer.blend(ConfigurationType, code='BIAS')

    def assertRejected(self, row, message):
        with self.assertRaises(ValidationError) as caught:
            row.clean()
            row.validate_constraints()
        self.assertIn(message, ' '.join(caught.exception.messages))

    def test_more_than_one_location_is_rejected(self):
        row = CalibrationSchedule(configuration_type=self.bias, site=self.site, telescope=self.telescope)
        self.assertRejected(row, 'Set at most one location')

    def test_a_location_with_an_instrument_type_is_allowed(self):
        CalibrationSchedule(configuration_type=self.bias, site=self.site,
                            instrument_type=self.instrument_type).clean()

    def test_an_offset_without_a_dark_bound_is_rejected(self):
        """A window sized by the length of the run has no room to be delayed into."""
        row = CalibrationSchedule(configuration_type=self.bias, sun_alt_start=6,
                                  sun_alt_end=None, window_offset_minutes=10)
        self.assertRejected(row, 'window_offset_minutes needs sun_alt_end')

    def test_an_offset_with_both_bounds_is_allowed(self):
        row = CalibrationSchedule(configuration_type=self.bias, sun_alt_start=-9,
                                  sun_alt_end=-12, window_offset_minutes=10)
        row.clean()
        row.validate_constraints()

    def test_a_twilight_window_must_start_at_the_higher_altitude(self):
        for when in (CalibrationSchedule.EVENING, CalibrationSchedule.MORNING, CalibrationSchedule.BOTH):
            for start, end in ((-18, -12), (-12, -12)):
                row = CalibrationSchedule(configuration_type=self.bias, when=when,
                                          sun_alt_start=start, sun_alt_end=end)
                self.assertRejected(row, 'sun_alt_start must be higher than sun_alt_end')

    def test_a_night_window_may_close_at_any_altitude(self):
        row = CalibrationSchedule(configuration_type=self.bias, when=CalibrationSchedule.NIGHT,
                                  sun_alt_start=-12, sun_alt_end=-15)
        row.clean()
        row.validate_constraints()

    def test_an_offset_does_not_take_its_dark_bound_from_a_broader_row(self):
        mixer.blend(CalibrationSchedule, configuration_type=self.bias,
                    instrument_type=self.instrument_type, instrument=None, telescope=None,
                    site=None, enabled=True, sun_alt_start=-9, sun_alt_end=-12, window_offset_minutes=None)
        row = CalibrationSchedule(configuration_type=self.bias, instrument=self.instrument,
                                  window_offset_minutes=10)
        self.assertRejected(row, 'window_offset_minutes needs sun_alt_end on the same row')


class EffectiveScheduleEndpointTest(BaseHardwareTest):
    """The resolved-settings endpoint clients read."""

    def setUp(self):
        super().setUp()
        self.bias = mixer.blend(ConfigurationType, code='BIAS')
        mixer.blend(ConfigurationTypeProperties, configuration_type=self.bias, instrument_type=self.instrument_type)
        self.url = reverse('calibrationschedule-effective')

    def _schedule(self, **kwargs):
        defaults = dict(configuration_type=self.bias, instrument_type=self.instrument_type,
                        instrument=None, telescope=None, site=None,
                        when=CalibrationSchedule.BOTH, enabled=True)
        return mixer.blend(CalibrationSchedule, **{**defaults, **kwargs})

    def _get(self, **params):
        return self.client.get(self.url, params)

    def _schedules(self):
        return self._get(site=self.site.code).json()['schedules']

    def test_site_is_required(self):
        self.assertEqual(self._get().status_code, 400)

    def test_an_unknown_site_is_not_found(self):
        self.assertEqual(self._get(site='nope').status_code, 404)

    def test_nothing_scheduled_returns_an_empty_list(self):
        r = self._get(site=self.site.code)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['schedules'], [])

    def test_a_row_resolves_for_every_twilight_it_covers(self):
        self._schedule(sun_alt_start=-6.0)
        got = self._schedules()
        self.assertEqual({row['when'] for row in got},
                         {CalibrationSchedule.EVENING, CalibrationSchedule.MORNING})
        self.assertTrue(all(row['sun_alt_start'] == -6.0 for row in got))
        self.assertTrue(all(row['instrument'] == self.instrument.code for row in got))
        self.assertTrue(all(row['direct_submission'] for row in got))

    def test_a_night_row_resolves_only_for_the_night(self):
        self._schedule(when=CalibrationSchedule.NIGHT, sun_alt_start=-12.0, sun_alt_end=-12.0)
        got = self._schedules()
        self.assertEqual([row['when'] for row in got], [CalibrationSchedule.NIGHT])
        self.assertFalse(got[0]['direct_submission'])

    def test_a_disabled_row_is_omitted(self):
        self._schedule(enabled=False)
        self.assertEqual(self._schedules(), [])

    def test_a_narrow_row_overrides_a_broad_one(self):
        self._schedule(sun_alt_start=-6.0, sun_alt_end=-12.0)
        self._schedule(instrument=self.instrument, instrument_type=None, sun_alt_start=None,
                       sun_alt_end=-10.0)
        got = self._schedules()
        self.assertTrue(all(row['sun_alt_end'] == -10.0 for row in got))
        self.assertTrue(all(row['sun_alt_start'] == -6.0 for row in got))  # inherited

    def test_another_site_is_not_included(self):
        self._schedule(site=mixer.blend(Site, code='oth'), instrument_type=None)
        self.assertEqual(self._schedules(), [])

    def test_a_site_row_skips_instruments_that_do_not_support_the_type(self):
        self._schedule(configuration_type=mixer.blend(ConfigurationType, code='SPECTRUM'),
                       site=self.site, instrument_type=None, when=CalibrationSchedule.NIGHT)
        self.assertEqual(self._schedules(), [])

    def test_a_disabled_instrument_is_omitted(self):
        self._schedule()
        self.instrument.state = Instrument.DISABLED
        self.instrument.save()
        self.assertEqual(self._schedules(), [])


class CalibrationScheduleApiTest(BaseHardwareTest):
    def setUp(self):
        super().setUp()
        self.bias = mixer.blend(ConfigurationType, code='BIAS')
        self.key = dict(configuration_type=self.bias, instrument_type=self.instrument_type,
                        when=CalibrationSchedule.BOTH)
        self.row = CalibrationSchedule.objects.create(**self.key)

    def assertRejected(self, serializer, message):
        self.assertFalse(serializer.is_valid())
        self.assertIn(message, json.dumps(serializer.errors))

    def test_the_database_rejects_a_duplicate_with_null_scope(self):
        with self.assertRaises(IntegrityError):
            CalibrationSchedule.objects.create(**self.key)

    def test_the_api_rejects_a_duplicate(self):
        serializer = CalibrationScheduleSerializer(data={
            'configuration_type': 'BIAS', 'instrument_type': self.instrument_type.code,
            'when': CalibrationSchedule.BOTH})
        self.assertRejected(serializer, 'already exists')

    def test_a_patch_cannot_add_a_second_location(self):
        self.row.instrument = self.instrument
        self.row.save()
        serializer = CalibrationScheduleSerializer(self.row, data={'site': self.site.code}, partial=True)
        self.assertRejected(serializer, 'Set at most one location')

    def test_the_api_checks_the_window_offset(self):
        serializer = CalibrationScheduleSerializer(self.row, data={'window_offset_minutes': 10},
                                                   partial=True)
        self.assertRejected(serializer, 'window_offset_minutes needs sun_alt_end')

    def test_anonymous_writes_are_rejected(self):
        response = self.client.post('/calibrationschedules/', {'configuration_type': 'BIAS'})
        self.assertIn(response.status_code, (401, 403))

    def test_the_list_filters_by_code(self):
        CalibrationSchedule.objects.create(configuration_type=self.bias, site=self.site)
        got = self.client.get('/calibrationschedules/', {'site': self.site.code}).json()['results']
        self.assertEqual([row['site'] for row in got], [self.site.code])

    def test_an_unknown_code_is_rejected(self):
        response = self.client.get('/calibrationschedules/', {'site': 'nope'})
        self.assertEqual(response.status_code, 400)


class ResolutionOrderTest(BaseHardwareTest):
    """matching() ranks every scope and twilight correctly against a full table."""

    # Index into `scopes` below, most specific first: instrument, telescope,
    # site and type, site, type, network. Scope 6 is another site and never matches.
    EXPECTED_SCOPE_ORDER = [5, 4, 3, 1, 2, 0]

    def setUp(self):
        super().setUp()
        self.types = [mixer.blend(ConfigurationType, code=c) for c in ('BIAS', 'DARK')]
        other_site = mixer.blend(Site, code='oth')

        scopes = [
            {},
            {'site': self.site},
            {'instrument_type': self.instrument_type},
            {'site': self.site, 'instrument_type': self.instrument_type},
            {'telescope': self.telescope},
            {'instrument': self.instrument},
            {'site': other_site},
        ]
        self.pks = {}
        for configuration_type in self.types:
            for i, scope in enumerate(scopes):
                for when in (CalibrationSchedule.EVENING, CalibrationSchedule.MORNING,
                             CalibrationSchedule.BOTH):
                    base = dict(instrument=None, telescope=None, instrument_type=None, site=None)
                    base.update(scope)
                    row = mixer.blend(CalibrationSchedule, configuration_type=configuration_type,
                                      when=when, enabled=(i != 0), window_count=i + 1, **base)
                    self.pks[configuration_type.code, i, when] = row.pk

    def test_rows_come_back_most_specific_first(self):
        rows = CalibrationSchedule.rows_by_configuration_type()
        for configuration_type in self.types:
            for when in (CalibrationSchedule.EVENING, CalibrationSchedule.MORNING,
                         CalibrationSchedule.BOTH):
                whens = [when] if when == CalibrationSchedule.BOTH else [when, CalibrationSchedule.BOTH]
                expected = [self.pks[configuration_type.code, i, w]
                            for i in self.EXPECTED_SCOPE_ORDER for w in whens]
                got = CalibrationSchedule.matching(self.instrument, configuration_type, when=when,
                                                   rows=rows[configuration_type.pk])
                self.assertEqual([r.pk for r in got], expected)
                # Without rows, the database query must give the same answer.
                got = CalibrationSchedule.matching(self.instrument, configuration_type, when=when)
                self.assertEqual([r.pk for r in got], expected)

    def test_the_instrument_row_wins_over_a_disabled_network_row(self):
        settings = CalibrationSchedule.effective(self.instrument, self.types[0],
                                                 when=CalibrationSchedule.EVENING)
        self.assertEqual(settings['window_count'], 6)


class CalibrationTargetTest(BaseHardwareTest):
    def setUp(self):
        super().setUp()
        self.spectrum = mixer.blend(ConfigurationType, code='SPECTRUM')

    def _data(self, **kwargs):
        return {'name': 'HD 1', 'ra': 10.0, 'dec': -20.0, 'configuration_type': 'SPECTRUM',
                'site': self.site.code, 'season_start': '01-01', 'season_end': '12-31', 'config': {}, **kwargs}

    def test_a_target_without_a_site_is_accepted(self):
        serializer = CalibrationTargetSerializer(data=self._data(site=None))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_season_dates_must_be_real_days(self):
        for bad in ('13-01', '02-30', '04-31', '1-05', '0101'):
            for boundary in ('season_start', 'season_end'):
                serializer = CalibrationTargetSerializer(data=self._data(**{boundary: bad}))
                self.assertFalse(serializer.is_valid(), (boundary, bad))
                self.assertEqual(set(serializer.errors), {boundary}, (boundary, bad))

    def test_a_leap_day_is_a_valid_season_boundary(self):
        serializer = CalibrationTargetSerializer(data=self._data(season_start='02-29', season_end='02-29'))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_a_season_is_required(self):
        serializer = CalibrationTargetSerializer(data=self._data(season_start='', season_end=''))
        self.assertFalse(serializer.is_valid())
        self.assertEqual(set(serializer.errors), {'season_start', 'season_end'})

    def test_a_valid_target_is_accepted(self):
        serializer = CalibrationTargetSerializer(data=self._data(season_start='11-01', season_end='02-28'))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_the_list_filters_by_configuration_type_and_site(self):
        season = dict(season_start='01-01', season_end='12-31')
        CalibrationTarget.objects.create(name='HD 1', ra=10, dec=-20, configuration_type=self.spectrum,
                                         site=self.site, **season)
        CalibrationTarget.objects.create(name='HD 2', ra=10, dec=-20, configuration_type=self.spectrum,
                                         site=mixer.blend(Site, code='oth'), **season)
        CalibrationTarget.objects.create(name='HD 3', ra=10, dec=-20, configuration_type=self.spectrum,
                                         site=None, **season)
        CalibrationTarget.objects.create(name='HD 4', ra=10, dec=-20,
                                         configuration_type=mixer.blend(ConfigurationType, code='STANDARD'),
                                         site=None, **season)
        got = self.client.get('/calibrationtargets/', {'configuration_type': 'SPECTRUM',
                                                       'site': self.site.code}).json()['results']
        self.assertEqual(sorted(t['name'] for t in got), ['HD 1', 'HD 3'])
        got = self.client.get('/calibrationtargets/').json()['results']
        self.assertEqual(len(got), 4)
