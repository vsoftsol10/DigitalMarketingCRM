import {
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";

import {
  Controller,
  useFormContext,
} from "react-hook-form";

import { TYPOGRAPHY } from "../../../theme/typography";

export default function FormTextField({
  name,
  label,
  required = false,
  placeholder = "",
  helperText,
  ...props
}) {
  const theme = useTheme();
  const {
    control,
  } = useFormContext();

  return (
    <Controller
      name={name}
      control={control}
      render={({
        field,
        fieldState,
      }) => (
        <Stack spacing={{ xs: 0.75, sm: 1 }} sx={{ minWidth: 0, width: "100%" }}>
          {label && (
            <Typography sx={{ ...TYPOGRAPHY.inputLabel, "@media (max-width: 599.95px)": { overflowWrap: "anywhere" } }}>
              {label}

              {required && (
                <Typography
                  component="span"
                  sx={{
                    color: "#EF4444",
                    ml: 0.5,
                  }}
                >
                  *
                </Typography>
              )}
            </Typography>
          )}

          <TextField
            {...field}
            fullWidth
            placeholder={placeholder}
            error={!!fieldState.error}
            helperText={
              fieldState.error?.message ||
              helperText
            }
            {...props}
            sx={{
              "& .MuiOutlinedInput-root": {
              height: { xs: 48, sm: 52 },
                borderRadius: "12px",

                "& fieldset": {
                  borderColor: "#E2E8F0",
                },

                "&:hover fieldset": {
                  borderColor: "#CBD5E1",
                },

                "&.Mui-focused fieldset": {
                  borderColor: "#2563EB",
                  borderWidth: 2,
                },
                ...(fieldState.error
                  ? {
                      "&.Mui-error .MuiOutlinedInput-notchedOutline, &.Mui-error:hover .MuiOutlinedInput-notchedOutline, &.Mui-error.Mui-focused .MuiOutlinedInput-notchedOutline": {
                        borderColor: theme.palette.error.main,
                      },
                    }
                  : {}),
              },

              "& input": TYPOGRAPHY.body,

              "& .MuiFormHelperText-root": {
                ...TYPOGRAPHY.helperText,
                ml: 0,
                maxWidth: "100%",
                whiteSpace: "normal",
                overflowWrap: "anywhere",
              },
              ...(fieldState.error
                ? {
                    "& .MuiFormHelperText-root.Mui-error": {
                      color: theme.palette.error.main,
                    },
                  }
                : {}),
              "@media (max-width: 599.95px)": {
                minWidth: 0,
                width: "100%",
              },
            }}
          />
        </Stack>
      )}
    />
  );
}
