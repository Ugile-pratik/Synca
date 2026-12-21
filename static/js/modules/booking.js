export function initBookingForm() {
  const bookingForm = document.getElementById('bookingForm');
  if (!bookingForm) {
    return;
  }

  const checkInInput = bookingForm.querySelector('input[name="check_in"]');
  const checkOutInput = bookingForm.querySelector('input[name="check_out"]');

  const stayDaysValue = document.getElementById('stayDaysValue');
  const stayRentValue = document.getElementById('stayRentValue');
  const startingRentValue = document.getElementById('startingRentValue');
  const securityDepositValue = document.getElementById('securityDepositValue');
  const estimatedTotalValue = document.getElementById('estimatedTotalValue');

  const parseNumber = (value) => {
    if (value === null || value === undefined) {
      return 0;
    }
    const parsed = Number(String(value));
    return Number.isFinite(parsed) ? parsed : 0;
  };

  const monthlyRent = parseNumber(bookingForm.dataset.monthlyRent);
  const depositApplicable = String(bookingForm.dataset.depositApplicable) === 'true';
  const securityDeposit = depositApplicable ? parseNumber(bookingForm.dataset.securityDeposit) : 0;
  const lockInMonths = parseInt(bookingForm.dataset.lockInMonths || '0', 10) || 0;

  const formatCurrency = (amount) => {
    if (!Number.isFinite(amount)) {
      return '—';
    }
    return Math.round(amount).toLocaleString('en-IN');
  };

  const addMonths = (isoDate, months) => {
    // isoDate: YYYY-MM-DD
    const parts = (isoDate || '').split('-').map((p) => parseInt(p, 10));
    if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) {
      return null;
    }
    const [year, month, day] = parts;
    const base = new Date(Date.UTC(year, month - 1, day));
    if (Number.isNaN(base.getTime())) {
      return null;
    }
    const targetMonthIndex = (month - 1) + months;
    const targetYear = year + Math.floor(targetMonthIndex / 12);
    const targetMonth = (targetMonthIndex % 12 + 12) % 12;

    // Clamp the day to last day of target month.
    const lastDay = new Date(Date.UTC(targetYear, targetMonth + 1, 0)).getUTCDate();
    const clampedDay = Math.min(day, lastDay);
    const out = new Date(Date.UTC(targetYear, targetMonth, clampedDay));
    return out.toISOString().slice(0, 10);
  };

  const calculateStaySummary = (checkIn, checkOut) => {
    const inDate = new Date(`${checkIn}T00:00:00Z`);
    const outDate = new Date(`${checkOut}T00:00:00Z`);
    if (Number.isNaN(inDate.getTime()) || Number.isNaN(outDate.getTime()) || outDate <= inDate) {
      return { durationLabel: '—', stayRent: NaN };
    }

    const msPerDay = 24 * 60 * 60 * 1000;
    const totalDays = Math.round((outDate.getTime() - inDate.getTime()) / msPerDay);

    let months = 0;
    while (true) {
      const next = addMonths(checkIn, months + 1);
      if (!next || next > checkOut) {
        break;
      }
      months += 1;
    }

    const anchorIso = months > 0 ? addMonths(checkIn, months) : checkIn;
    const anchorDate = new Date(`${anchorIso}T00:00:00Z`);
    const remainingDays = Math.round((outDate.getTime() - anchorDate.getTime()) / msPerDay);

    const parts = [];
    if (months > 0) {
      parts.push(`${months} month${months === 1 ? '' : 's'}`);
    }
    if (remainingDays > 0) {
      parts.push(`${remainingDays} day${remainingDays === 1 ? '' : 's'}`);
    }
    const text = parts.join(', ');
    const durationLabel = months > 0 ? `${text} (${totalDays} days)` : text;

    let stayRent = months * monthlyRent;
    if (remainingDays > 0) {
      const nextAnchorIso = addMonths(checkIn, months + 1);
      const nextAnchorDate = new Date(`${nextAnchorIso}T00:00:00Z`);
      const monthDays = Math.max(1, Math.round((nextAnchorDate.getTime() - anchorDate.getTime()) / msPerDay));
      stayRent += (monthlyRent * remainingDays) / monthDays;
    }

    return { durationLabel, stayRent };
  };

  const recalc = (event) => {
    const checkIn = checkInInput?.value;
    if (!checkInInput || !checkOutInput || !checkIn) {
      return;
    }

    // Enforce minimum check-out when lock-in applies, or keep check-out after check-in.
    if (lockInMonths > 0) {
      const minCheckout = addMonths(checkIn, lockInMonths);
      if (minCheckout) {
        checkOutInput.min = minCheckout;
        if (!checkOutInput.value || checkOutInput.value < minCheckout) {
          checkOutInput.value = minCheckout;
        }
      }
    } else if (event?.target === checkInInput && (!checkOutInput.value || checkOutInput.value <= checkIn)) {
      const nextMonth = addMonths(checkIn, 1);
      if (nextMonth) {
        checkOutInput.value = nextMonth;
      }
    }

    const { durationLabel, stayRent } = calculateStaySummary(checkIn, checkOutInput.value);

    if (stayDaysValue) {
      stayDaysValue.textContent = durationLabel;
    }
    if (stayRentValue) {
      stayRentValue.textContent = formatCurrency(stayRent);
    }

    // Starting payment always collects 1 fixed month's rent + deposit,
    // regardless of whether a month has 28, 29, 30, or 31 days.
    const startingRounded = Math.round(monthlyRent);
    const depositRounded = Math.round(securityDeposit);
    if (startingRentValue) {
      startingRentValue.textContent = formatCurrency(startingRounded);
    }
    if (securityDepositValue) {
      securityDepositValue.textContent = formatCurrency(depositRounded);
    }
    if (estimatedTotalValue) {
      estimatedTotalValue.textContent = formatCurrency(startingRounded + depositRounded);
    }
  };

  if (checkInInput && checkOutInput) {
    checkInInput.addEventListener('change', recalc);
    checkOutInput.addEventListener('change', recalc);
    recalc();
  }

  bookingForm.addEventListener('submit', () => {
    const confirmBtn = document.getElementById('confirmBtn');
    const spinner = document.getElementById('spinner');
    const btnText = document.getElementById('btnText');

    if (confirmBtn) {
      confirmBtn.disabled = true;
    }
    if (spinner) {
      spinner.classList.remove('d-none');
    }
    if (btnText) {
      btnText.textContent = ' Processing...';
    }
  });
}

export default initBookingForm;
