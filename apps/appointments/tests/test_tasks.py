from datetime import date, time, datetime, timedelta
from django.test import TestCase, override_settings
from django.core import mail
from django.utils import timezone
from apps.accounts.models import User
from apps.doctors.models import Department, DoctorProfile, DoctorSchedule
from apps.appointments.models import Appointment
from apps.appointments.tasks import (
    release_unpaid_slot_task,
    send_appointment_reminders_task,
    send_booking_confirmation_email_task,
    cleanup_expired_holds_task,
)

@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'
)
class CeleryTaskEngineTests(TestCase):
    """
    Verification suite for Celery background tasks:
    - 10-minute delayed slot auto-release
    - 15-minute periodic consultation reminder engine
    - Transactional booking confirmation email notifications
    - Expired holds cleanup sweeper
    """

    def setUp(self):
        mail.outbox.clear()
        self.dept = Department.objects.create(name='Cardiology', icon_name='heart-pulse')

        self.doc_user = User.objects.create_user(
            email='dr.suman@hospital.com',
            password='Password123!',
            full_name='Dr. Suman KC',
            role=User.Role.DOCTOR
        )
        self.doctor = DoctorProfile.objects.create(
            user=self.doc_user,
            department=self.dept,
            nmc_number='99887',
            fee_physical=1000,
            fee_video=1200,
            is_verified=True,
            is_available_for_telemed=True
        )

        self.patient_user = User.objects.create_user(
            email='patient.test@example.com',
            password='Password123!',
            full_name='Hari Bahadur',
            role=User.Role.PATIENT
        )

    def test_release_unpaid_slot_task_releases_expired_hold(self):
        """Delayed task should release slots held > 10 min without payment."""
        appointment = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=1),
            start_time=time(10, 0),
            end_time=time(10, 20),
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at=timezone.now() - timedelta(seconds=10)  # Lapsed
        )

        result = release_unpaid_slot_task(str(appointment.id))
        self.assertEqual(result, "RELEASED")

        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.Status.CANCELLED)

    def test_release_unpaid_slot_task_retains_active_hold(self):
        """Delayed task does not cancel holds that have not yet expired."""
        appointment = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=1),
            start_time=time(11, 0),
            end_time=time(11, 20),
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at=timezone.now() + timedelta(minutes=5)
        )

        result = release_unpaid_slot_task(str(appointment.id))
        self.assertEqual(result, "STILL_ACTIVE")

        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.Status.PENDING_PAYMENT)

    def test_release_unpaid_slot_task_ignores_paid_confirmed_appointments(self):
        """Paid/confirmed appointments must never be cancelled by the release task."""
        appointment = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=1),
            start_time=time(14, 0),
            end_time=time(14, 20),
            status=Appointment.Status.CONFIRMED,
            expires_at=timezone.now() - timedelta(minutes=20)
        )

        result = release_unpaid_slot_task(str(appointment.id))
        self.assertEqual(result, "ALREADY_CONFIRMED")

        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.Status.CONFIRMED)

    def test_send_appointment_reminders_task_dispatches_emails_and_flags_record(self):
        """Periodic reminder task sends notification emails to patient & doctor and sets reminder_sent."""
        now = timezone.localtime()
        # Create an upcoming appointment starting 20 minutes from now
        appt_time = (now + timedelta(minutes=20)).time()
        appt_end = (now + timedelta(minutes=40)).time()

        appointment = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=now.date(),
            start_time=appt_time,
            end_time=appt_end,
            consultation_type=Appointment.ConsultationType.TELEMEDICINE,
            status=Appointment.Status.CONFIRMED,
            reminder_sent=False,
            expires_at=timezone.now() + timedelta(hours=1)
        )

        reminded_count = send_appointment_reminders_task()
        self.assertGreaterEqual(reminded_count, 1)

        appointment.refresh_from_db()
        self.assertTrue(appointment.reminder_sent)

        # 2 emails: 1 to patient, 1 to doctor
        self.assertGreaterEqual(len(mail.outbox), 2)
        recipients = [m.to[0] for m in mail.outbox]
        self.assertIn(self.patient_user.email, recipients)
        self.assertIn(self.doc_user.email, recipients)

        # Idempotency test: subsequent execution should NOT re-send
        mail.outbox.clear()
        subsequent_count = send_appointment_reminders_task()
        self.assertEqual(subsequent_count, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_send_booking_confirmation_email_task_sends_receipt(self):
        """Async booking confirmation email transmits details and telemed room link."""
        appointment = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=2),
            start_time=time(9, 30),
            end_time=time(9, 50),
            consultation_type=Appointment.ConsultationType.TELEMEDICINE,
            status=Appointment.Status.PENDING,
            expires_at=timezone.now() + timedelta(hours=1)
        )

        success = send_booking_confirmation_email_task(str(appointment.id))
        self.assertTrue(success)
        self.assertEqual(len(mail.outbox), 1)

        sent_mail = mail.outbox[0]
        self.assertIn(self.patient_user.email, sent_mail.to)
        self.assertIn("Dr. Suman KC", sent_mail.subject)
        self.assertIn("Consultation Details", sent_mail.body)

    def test_cleanup_expired_holds_task(self):
        """Cleanup sweeper transitions expired holds to EXPIRED status."""
        expired_hold = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=1),
            start_time=time(15, 0),
            end_time=time(15, 20),
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at=timezone.now() - timedelta(minutes=5)
        )
        active_hold = Appointment.objects.create(
            patient=self.patient_user,
            doctor=self.doctor,
            appointment_date=timezone.localdate() + timedelta(days=1),
            start_time=time(16, 0),
            end_time=time(16, 20),
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at=timezone.now() + timedelta(minutes=8)
        )

        cleaned = cleanup_expired_holds_task()
        self.assertGreaterEqual(cleaned, 1)

        expired_hold.refresh_from_db()
        self.assertEqual(expired_hold.status, Appointment.Status.EXPIRED)

        active_hold.refresh_from_db()
        self.assertEqual(active_hold.status, Appointment.Status.PENDING_PAYMENT)
