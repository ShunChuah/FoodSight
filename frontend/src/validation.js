export const GENERIC_ERROR = 'Something went wrong. Please try again.'

export const emailRules = {
  required: 'Email is required.',
  // Exactly one @, nothing empty around it, a dot after it. Defect D1: the old /^\S+@\S+\.\S+$/
  // let "alice@@example.com" through (\S matches @), which the backend then refused.
  pattern: { value: /^[^\s@]+@[^\s@]+\.[^\s@]+$/, message: 'Enter a valid email address.' },
}

// Mirrors PASSWORD_RULES in backend/app/auth/manager.py, which is the real check.
export const meetsPasswordRule = (value) =>
  value.length >= 8 &&
  /[A-Z]/.test(value) &&
  /[a-z]/.test(value) &&
  /\d/.test(value) &&
  /[^A-Za-z0-9]/.test(value)

export const newPasswordRules = {
  required: 'Password is required.',
  validate: (value) =>
    meetsPasswordRule(value) ||
    'Use at least 8 characters with an uppercase letter, a lowercase letter, a number and a special character.',
}

export const confirmPasswordRules = (getValues) => ({
  required: 'Please confirm your password.',
  validate: (value) => value === getValues('password') || 'Passwords do not match.',
})
