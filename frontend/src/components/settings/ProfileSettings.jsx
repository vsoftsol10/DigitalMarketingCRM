import {
  Paper,
  Box,
} from "@mui/material";

import ProfileForm from "./ProfileForm";
import { settingsGlassCardSx } from "./settingsGlassSx";

export default function ProfileSettings({
  profile,
  loading = false,
  error = null,
  uploadProgress = 0,
  uploadStage = "",
  onSubmit,
}) {
  return (
    <Paper
      elevation={0}
      sx={{
        ...settingsGlassCardSx,
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          width: "100%",
          boxSizing: "border-box",
          py: {
            xs: 2.5,
            sm: 3,
          },
          px: { xs: 2, sm: 3 },
        }}
      >
        <ProfileForm
          profile={profile}
          loading={loading}
          error={error}
          uploadProgress={uploadProgress}
          uploadStage={uploadStage}
          onSubmit={onSubmit}
        />
      </Box>
    </Paper>
  );
}
