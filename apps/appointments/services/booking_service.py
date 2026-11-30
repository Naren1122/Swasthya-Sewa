import logging
from datetime import date, time, datetime, timedelta
from typing import Optional
import uuid
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.shortcuts import get_object_or_404
from apps.accounts.models import User
from apps.doctors.models import DoctorProfile, DoctorSchedule, DoctorLeave
from apps.appointments.models import Appointment
from apps.appointments.exceptions import (
    SlotUnavailableError,
    SelfBookingError,
    DoctorUnavailableError,
    BookingError,
)

logger = logging.getLogger(__name__)

def hold_appointment_slot(
    patient: User,
    doctor_id: uuid.UUID,
    target_date: date,
    start_time: time,
    consultation_type: str = Appointment.ConsultationType.PHYSICAL,
    patient_notes: str = ""
) -> Appointment:
    """
    Atomic Slot Reservation Engine.
    
    Places a 10-minute hold lock on a doctor's consultation slot.
    Guarantees concurrency safety using PostgreSQL row-level locks (select_for_update)
    within an atomic transaction, preventing double-bookings.
    """
    today = timezone.localdate()
    now_time = timezone.localtime().time()

    # 1. Past-date guard
    if target_date < today or (target_date == today and start_time <= now_time):
        raise SlotUnavailableError("Cannot reserve slots in the past.")

    # 2. Doctor Retrieval
    doctor = get_object_or_404(DoctorProfile, id=doctor_id, is_verified=True)

    # 3. Self-Booking Prevention (Option 1 Guardrail)
    if doctor.user_id == patient.id:
        raise SelfBookingError("You cannot book an appointment with yourself.")

    # 4. Doctor Leave Guard
    if DoctorLeave.objects.filter(doctor=doctor, leave_date=target_date).exists():
        raise DoctorUnavailableError("Doctor is on approved leave on this date.")

    # 5. Shift Schedule Verification & Slot Duration Lookup
    weekday = target_date.weekday()
    schedule = DoctorSchedule.objects.filter(
        doctor=doctor,
        day_of_week=weekday,
        is_active=True,
        start_time__lte=start_time,
        end_time__gt=start_time
    ).first()

    if not schedule:
        raise DoctorUnavailableError("Doctor has no active working shift covering this time.")

    # Calculate slot end time based on doctor's configured duration (e.g. 20 min)
    duration = timedelta(minutes=schedule.slot_duration_minutes)
    start_dt = datetime.combine(target_date, start_time)
    end_time = (start_dt + duration).time()

    # 6. ATOMIC TRANSACTION & PESSIMISTIC ROW LOCKING
    with transaction.atomic():
        # Check if THIS user already has an active hold on this exact slot (idempotent re-open)
        my_existing_hold = Appointment.objects.select_for_update().filter(
            doctor=doctor,
            appointment_date=target_date,
            start_time=start_time,
            patient=patient,
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at__gt=timezone.now()
        ).first()

        if my_existing_hold:
            if consultation_type:
                my_existing_hold.consultation_type = consultation_type
            if patient_notes:
                my_existing_hold.patient_notes = patient_notes.strip()
            my_existing_hold.save(update_fields=['consultation_type', 'patient_notes', 'updated_at'])
            return my_existing_hold

        # Check for active conflicting appointments (Confirmed, Accepted, Pending Review, OR Active 10-minute Hold by OTHER patients)
        active_conflict = Appointment.objects.select_for_update().filter(
            doctor=doctor,
            appointment_date=target_date,
            start_time=start_time,
            status__in=[
                Appointment.Status.PENDING,
                Appointment.Status.ACCEPTED,
                Appointment.Status.CONFIRMED,
                Appointment.Status.PENDING_PAYMENT,
            ]
        ).filter(
            Q(status__in=[
                Appointment.Status.PENDING,
                Appointment.Status.ACCEPTED,
                Appointment.Status.CONFIRMED,
            ]) | Q(expires_at__gt=timezone.now())
        ).exists()

        if active_conflict:
            raise SlotUnavailableError("This slot was just claimed by another patient. Please choose another time.")

        # Release any previous active unpaid hold for this patient with this doctor (switching slots seamlessly)
        Appointment.objects.filter(
            doctor=doctor,
            patient=patient,
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at__gt=timezone.now()
        ).update(status=Appointment.Status.CANCELLED)

        # 7. Create Appointment with 10-Minute Hold Window
        expires_at = timezone.now() + timedelta(minutes=10)
        
        appointment = Appointment(
            patient=patient,
            doctor=doctor,
            appointment_date=target_date,
            start_time=start_time,
            end_time=end_time,
            consultation_type=consultation_type,
            status=Appointment.Status.PENDING_PAYMENT,
            expires_at=expires_at,
            patient_notes=patient_notes.strip() if patient_notes else ""
        )
        appointment.generate_telemed_room_id()
        appointment.full_clean()
        appointment.save()

        # Enqueue delayed Celery task for automatic slot release after 10 minutes
        try:
            from apps.appointments.tasks import release_unpaid_slot_task
            transaction.on_commit(
                lambda: release_unpaid_slot_task.apply_async(args=[str(appointment.id)], countdown=600)
            )
        except Exception as err:
            logger.warning("Could not enqueue release_unpaid_slot_task: %s", err)

        return appointment


def cancel_appointment_hold(user: User, appointment_id: uuid.UUID) -> bool:
    """
    Releases an active 10-minute slot hold, making the slot available again immediately.
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id,
            patient=user,
            status=Appointment.Status.PENDING_PAYMENT
        ).first()

        if not appointment:
            return False

        appointment.status = Appointment.Status.CANCELLED
        appointment.save(update_fields=['status'])
        return True


def confirm_appointment_booking(
    user: User,
    appointment_id: uuid.UUID,
    consultation_type: Optional[str] = None,
    patient_notes: str = ""
) -> Appointment:
    """
    Confirms an active 10-minute slot hold, transitioning it to PENDING status
    for the doctor's clinical review and acceptance.
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id,
            patient=user
        ).first()

        if not appointment:
            raise BookingError("Appointment record not found or access denied.")

        if appointment.status in [Appointment.Status.PENDING, Appointment.Status.ACCEPTED, Appointment.Status.CONFIRMED]:
            return appointment

        if appointment.status != Appointment.Status.PENDING_PAYMENT:
            raise SlotUnavailableError(f"Cannot submit appointment with status {appointment.get_status_display()}.")

        if appointment.expires_at <= timezone.now():
            appointment.status = Appointment.Status.EXPIRED
            appointment.save(update_fields=['status'])
            raise SlotUnavailableError("Your 10-minute slot hold has expired. Please select another time.")

        # Update consultation mode if valid
        if consultation_type in Appointment.ConsultationType.values:
            if consultation_type == Appointment.ConsultationType.TELEMEDICINE and not appointment.doctor.is_available_for_telemed:
                raise DoctorUnavailableError("This doctor is currently not offering video teleconsultations.")
            appointment.consultation_type = consultation_type

        if patient_notes:
            appointment.patient_notes = patient_notes.strip()

        # Generate encrypted telemed room ID if video mode
        if appointment.consultation_type == Appointment.ConsultationType.TELEMEDICINE:
            appointment.generate_telemed_room_id()

        appointment.status = Appointment.Status.PENDING
        appointment.full_clean()
        appointment.save()

        # Enqueue async transactional confirmation email task
        try:
            from apps.appointments.tasks import send_booking_confirmation_email_task
            transaction.on_commit(
                lambda: send_booking_confirmation_email_task.delay(str(appointment.id))
            )
        except Exception as err:
            logger.warning("Could not enqueue send_booking_confirmation_email_task: %s", err)

        return appointment


def accept_appointment(doctor_user: User, appointment_id: uuid.UUID) -> Appointment:
    """
    Doctor reviews and accepts a pending consultation request.
    Transitions status: PENDING -> ACCEPTED.
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id,
            doctor__user=doctor_user
        ).first()

        if not appointment:
            raise BookingError("Appointment not found or you are not authorized to accept it.")

        if appointment.status != Appointment.Status.PENDING:
            raise BookingError(f"Cannot accept appointment with status {appointment.get_status_display()}.")

        appointment.status = Appointment.Status.ACCEPTED
        if appointment.consultation_type == Appointment.ConsultationType.TELEMEDICINE and not appointment.telemed_room_id:
            appointment.generate_telemed_room_id()

        appointment.save(update_fields=['status', 'telemed_room_id', 'updated_at'])
        return appointment


def process_appointment_refund(appointment: Appointment, reason: str = "") -> None:
    """
    Refunds any successful online payments associated with this appointment.
    Gracefully handles Khalti refund API and updates payment status to REFUNDED.
    """
    from apps.payments.models import Payment
    from apps.payments.services.khalti_service import KhaltiPaymentService

    successful_payments = appointment.payments.filter(status=Payment.Status.SUCCESS)
    for payment in successful_payments:
        refund_data = {}
        if payment.gateway == Payment.Gateway.KHALTI and payment.gateway_ref:
            _, refund_data = KhaltiPaymentService.refund_payment(
                pidx=payment.gateway_ref,
                reason=reason
            )
        payment.mark_refunded(reason=reason, response_data=refund_data)


def reject_appointment(doctor_user: User, appointment_id: uuid.UUID, reason: str = "") -> Appointment:
    """
    Doctor rejects a pending consultation request, releasing the slot.
    Transitions status: PENDING -> REJECTED.
    Automatically refunds any successful online payments.
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id,
            doctor__user=doctor_user
        ).first()

        if not appointment:
            raise BookingError("Appointment not found or you are not authorized to reject it.")

        if appointment.status != Appointment.Status.PENDING:
            raise BookingError(f"Cannot reject appointment with status {appointment.get_status_display()}.")

        appointment.status = Appointment.Status.REJECTED
        if reason:
            appointment.patient_notes = (appointment.patient_notes + f"\n[Rejected]: {reason}").strip()

        appointment.save(update_fields=['status', 'patient_notes', 'updated_at'])

        # Auto-refund any online payment
        refund_reason = f"Doctor rejected consultation: {reason}" if reason else "Doctor rejected consultation"
        process_appointment_refund(appointment, reason=refund_reason)

        return appointment


def complete_appointment(doctor_user: User, appointment_id: uuid.UUID) -> Appointment:
    """
    Doctor marks a finished consultation as completed.
    Transitions status: ACCEPTED / CONFIRMED -> COMPLETED.
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id,
            doctor__user=doctor_user
        ).first()

        if not appointment:
            raise BookingError("Appointment not found or you are not authorized to complete it.")

        if appointment.status not in [Appointment.Status.ACCEPTED, Appointment.Status.CONFIRMED]:
            raise BookingError(f"Cannot complete appointment with status {appointment.get_status_display()}.")

        appointment.status = Appointment.Status.COMPLETED
        appointment.save(update_fields=['status', 'updated_at'])
        return appointment


def cancel_confirmed_appointment(
    user: User,
    appointment_id: uuid.UUID,
    cancellation_reason: str = ""
) -> Appointment:
    """
    Cancels an appointment (callable by patient or doctor).
    """
    with transaction.atomic():
        appointment = Appointment.objects.select_for_update().filter(
            id=appointment_id
        ).filter(
            Q(patient=user) | Q(doctor__user=user)
        ).first()

        if not appointment:
            raise BookingError("Appointment not found or you are not authorized to cancel it.")

        if appointment.status in [
            Appointment.Status.CANCELLED,
            Appointment.Status.REJECTED,
            Appointment.Status.EXPIRED,
            Appointment.Status.COMPLETED,
        ]:
            raise BookingError(f"Cannot cancel appointment with status {appointment.get_status_display()}.")

        appointment.status = Appointment.Status.CANCELLED
        if cancellation_reason:
            appointment.patient_notes = (appointment.patient_notes + f"\n[Cancelled]: {cancellation_reason}").strip()
        appointment.save(update_fields=['status', 'patient_notes', 'updated_at'])

        # Auto-refund any online payment
        refund_reason = f"Cancelled: {cancellation_reason}" if cancellation_reason else "Consultation cancelled"
        process_appointment_refund(appointment, reason=refund_reason)

        return appointment


def release_expired_holds() -> int:
    """
    Sweeper routine to transition lapsed holds to EXPIRED status.
    Called periodically or before slot calculation queries.
    """
    now = timezone.now()
    count = Appointment.objects.filter(
        status=Appointment.Status.PENDING_PAYMENT,
        expires_at__lte=now
    ).update(status=Appointment.Status.EXPIRED)
    return count
