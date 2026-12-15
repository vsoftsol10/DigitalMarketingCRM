import { Box, Stack, Typography } from "@mui/material";
import { TYPOGRAPHY } from "../../../theme/typography";

export default function FormSection({
  title,
  description,
  children,
  spacing = { xs: 2.5, sm: 4 },
}) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Stack spacing={spacing} sx={{ minWidth: 0 }}>
        <Stack spacing={0.5}>
          <Typography sx={TYPOGRAPHY.sectionTitle}>
            {title}
          </Typography>

          {description && (
            <Typography sx={{ ...TYPOGRAPHY.sectionDescription, overflowWrap: "anywhere" }}>
              {description}
            </Typography>
          )}
        </Stack>

        {children}
      </Stack>
    </Box>
  );
}
