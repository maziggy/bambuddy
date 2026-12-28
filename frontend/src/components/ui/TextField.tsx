import {
  forwardRef,
  type ChangeEventHandler,
  type InputHTMLAttributes,
  type ReactNode,
} from 'react';

import { FormField } from './FormField';

export const controlClass =
  // Under 768px a literal 16px font size stops iOS Safari from auto-zooming
  // the viewport when a field is focused (the 14.4px root would otherwise
  // compute below the 16px zoom threshold). Desktop keeps inheriting the
  // surrounding text size, including text-sm form layouts.
  'w-full h-[38px] px-3 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white placeholder:text-bambu-gray focus:border-bambu-green focus:outline-none focus:ring-2 focus:ring-bambu-green/30 disabled:opacity-50 disabled:cursor-not-allowed max-[768px]:min-h-11 max-[768px]:text-[16px]';

type TextFieldValueHandler = {
  onValueChange?: (value: string) => void;
  onChange?: ChangeEventHandler<HTMLInputElement>;
};

export type TextFieldProps = Omit<
  InputHTMLAttributes<HTMLInputElement>,
  'value' | 'onChange' | 'size'
> & {
  value?: string | number;
  label?: ReactNode;
  helperText?: ReactNode;
  error?: ReactNode;
} & TextFieldValueHandler;

export const TextField = forwardRef<HTMLInputElement, TextFieldProps>(function TextField(
  {
    id,
    label,
    helperText,
    error,
    required,
    className = '',
    value,
    onValueChange,
    onChange,
    'aria-describedby': externalDescribedBy,
    'aria-invalid': externalInvalid,
    ...props
  },
  ref,
) {
  return (
    <FormField
      id={id}
      label={label}
      helperText={helperText}
      error={error}
      required={required}
    >
      {({ controlId, describedBy, invalid }) => (
        <input
          {...props}
          ref={ref}
          id={controlId}
          value={value ?? ''}
          required={required}
          aria-describedby={
            [externalDescribedBy, describedBy].filter(Boolean).join(' ') || undefined
          }
          aria-invalid={invalid ? true : externalInvalid}
          className={`${controlClass} ${className}`}
          onChange={(event) => {
            onValueChange?.(event.target.value);
            onChange?.(event);
          }}
        />
      )}
    </FormField>
  );
});
