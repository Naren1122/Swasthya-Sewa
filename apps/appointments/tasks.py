import logging
from datetime import datetime, timedelta
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from celery import shared_task
from apps.appointments.models import Appointment

logger = logging.getLogger(__name__)

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def release_unpaid_slot_task(self, appointment_id: str):
    """
    Delayed Celery Task (countdown=600 seconds / 10 minutes).
    Atomic, pessimistic lock check to release abandoned slot holds if
    payment or confirmation was not completed within the 10-minute window.
    """
    logger.info("Executing release_unpaid_slot_task for appointment %s", appointment_id)
    try:
        with transaction.atomic():
            appointment = Appointment.objects.select_for_update().filter(id=appointment_id).first()
            if not appointment:
                logger.warning("Appointment %s not found during slot release task", appointment_id)
                return "NOT_FOUND"

            # Check if appointment is still in PENDING_PAYMENT
            if appointment.status == Appointment.Status.PENDING_PAYMENT:
                # If hold expired, mark CANCELLED to return slot to public pool
                if appointment.expires_at <= timezone.now():
                    appointment.status = Appointment.Status.CANCELLED
                    appointment.save(update_fields=['status', 'updated_at'])
                    logger.info("Auto-released abandoned slot for appointment %s", appointment_id)
                    return "RELEASED"
                else:
                    logger.info("Hold for appointment %s extended or still active", appointment_id)
                    return "STILL_ACTIVE"
            else:
                logger.info("Appointment %s already moved to status %s; no release needed", appointment_id, appointment.status)
                return f"ALREADY_{appointment.status}"

    except Exception as exc:
        logger.error("Error in release_unpaid_slot_task for appointment %s: %s", appointment_id, exc)
        raise self.retry(exc=exc)


@shared_task
def send_appointment_reminders_task():
    """
    Periodic Celery Beat Cron Task (Every 15 Minutes).
    Scans for upcoming confirmed/accepted consultations starting within the next
    30 minutes that have not yet received an automated reminder notification.
    """
    logger.info("Executing periodic send_appointment_reminders_task...")
    now = timezone.localtime()
    today = now.date()
    current_time = now.time()
    
    # Target window: appointments starting between now and next 35 minutes
    threshold_dt = now + timedelta(minutes=35)
    threshold_time = threshold_dt.time()

    # Query matching appointments
    appointments = Appointment.objects.select_related(
        'patient', 'doctor__user', 'doctor__department'
    ).filter(
        status__in=[Appointment.Status.ACCEPTED, Appointment.Status.CONFIRMED],
        appointment_date=today,
        start_time__gte=current_time,
        start_time__lte=threshold_time,
        reminder_sent=False
    )

    sent_count = 0
    site_url = getattr(settings, 'SITE_URL', 'http://127.0.0.1:8000')

    for appt in appointments:
        try:
            patient = appt.patient
            doctor_user = appt.doctor.user
            doctor_profile = appt.doctor
            time_str = f"{appt.start_time.strftime('%I:%M %p')} – {appt.end_time.strftime('%I:%M %p')}"

            # 1. Dispatch Patient Reminder Email
            if appt.consultation_type == Appointment.ConsultationType.TELEMEDICINE:
                room_url = f"{site_url}/telemed/room/{appt.id}/"
                mode_instructions = (
                    f"This is an HD Video Teleconsultation.\n"
                    f"Join your encrypted consultation room directly in your browser:\n{room_url}\n"
                    f"Please ensure your camera and microphone are ready."
                )
            else:
                mode_instructions = (
                    f"This is an In-Person Hospital Consultation.\n"
                    f"Please report to the OPD Reception Counter 15 minutes prior to {appt.start_time.strftime('%I:%M %p')}.\n"
                    f"Reference Number: #{str(appt.id)[:8].upper()}"
                )

            patient_subject = f"Reminder: Your Consultation with Dr. {doctor_user.full_name} starts at {appt.start_time.strftime('%I:%M %p')}"
            patient_message = (
                f"Dear {patient.full_name},\n\n"
                f"This is a reminder that your medical consultation is starting shortly.\n\n"
                f"• Doctor: Dr. {doctor_user.full_name} ({doctor_profile.department.name})\n"
                f"• NMC Registration: #{doctor_profile.nmc_number}\n"
                f"• Date: {appt.appointment_date.strftime('%A, %B %d, %Y')}\n"
                f"• Scheduled Time: {time_str}\n\n"
                f"{mode_instructions}\n\n"
                f"Swasthya-Sewa Healthcare Services"
            )

            send_mail(
                subject=patient_subject,
                message=patient_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[patient.email],
                fail_silently=True
            )

            # 2. Dispatch Doctor Reminder Email
            doctor_subject = f"Clinical Reminder: Patient {patient.full_name} at {appt.start_time.strftime('%I:%M %p')}"
            doctor_message = (
                f"Dr. {doctor_user.full_name},\n\n"
                f"You have an upcoming consultation with {patient.full_name}.\n\n"
                f"• Patient: {patient.full_name} ({patient.email})\n"
                f"• Time Window: {time_str}\n"
                f"• Mode: {appt.get_consultation_type_display()}\n\n"
                f"Access your patient consultation queue:\n{site_url}/doctor/dashboard/\n\n"
                f"Swasthya-Sewa Clinical Desk"
            )

            send_mail(
                subject=doctor_subject,
                message=doctor_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[doctor_user.email],
                fail_silently=True
            )

            appt.reminder_sent = True
            appt.save(update_fields=['reminder_sent', 'updated_at'])
            sent_count += 1
            logger.info("Sent reminders for appointment %s", appt.id)

        except Exception as err:
            logger.error("Failed sending reminder for appointment %s: %s", appt.id, err)

    logger.info("send_appointment_reminders_task completed. Reminded %d appointments.", sent_count)
    return sent_count


@shared_task
def send_booking_confirmation_email_task(appointment_id: str):
    """
    Async Transactional Email Task.
    Dispatches verified appointment booking receipt email to patient
    immediately following payment confirmation or checkout submission.
    """
    logger.info("Executing send_booking_confirmation_email_task for %s", appointment_id)
    try:
        appt = Appointment.objects.select_related(
            'patient', 'doctor__user', 'doctor__department'
        ).filter(id=appointment_id).first()

        if not appt:
            logger.warning("Appointment %s not found for confirmation email", appointment_id)
            return False

        patient = appt.patient
        doctor_user = appt.doctor.user
        doctor_profile = appt.doctor
        site_url = getattr(settings, 'SITE_URL', 'http://127.0.0.1:8000')
        receipt_url = f"{site_url}/appointments/{appt.id}/"
        time_str = f"{appt.start_time.strftime('%I:%M %p')} – {appt.end_time.strftime('%I:%M %p')}"

        if appt.consultation_type == Appointment.ConsultationType.TELEMEDICINE:
            telemed_info = f"HD Video Room Link:\n{site_url}/telemed/room/{appt.id}/\n"
        else:
            telemed_info = f"Hospital Visit: Please present at OPD Desk 15 minutes before your slot.\n"

        subject = f"Consultation Confirmed: Dr. {doctor_user.full_name} on {appt.appointment_date.strftime('%b %d')}"
        message = (
            f"Dear {patient.full_name},\n\n"
            f"Your medical consultation booking has been successfully recorded!\n\n"
            f"--- Consultation Details ---\n"
            f"• Reference ID: #{str(appt.id)[:8].upper()}\n"
            f"• Attending Doctor: Dr. {doctor_user.full_name}\n"
            f"• Department / Specialty: {doctor_profile.department.name}\n"
            f"• Date: {appt.appointment_date.strftime('%A, %B %d, %Y')}\n"
            f"• Time Window: {time_str}\n"
            f"• Consultation Mode: {appt.get_consultation_type_display()}\n"
            f"• Fee: NPR {appt.fee:.0f}\n\n"
            f"{telemed_info}\n"
            f"View your official booking receipt & prescription anytime:\n{receipt_url}\n\n"
            f"Thank you for choosing Swasthya-Sewa.\n"
            f"Swasthya-Sewa Healthcare Team"
        )

        send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[patient.email],
            fail_silently=True
        )
        logger.info("Confirmation email sent for appointment %s", appointment_id)
        return True

    except Exception as exc:
        logger.error("Failed sending confirmation email for %s: %s", appointment_id, exc)
        return False


@shared_task
def cleanup_expired_holds_task():
    """
    Periodic cleanup task to release all lapsed holds.
    """
    from apps.appointments.services.booking_service import release_expired_holds
    count = release_expired_holds()
    logger.info("Periodic cleanup released %d expired holds", count)
    return count
