import { Box, Button, Typography } from "@mui/material";
import ArrowBackRoundedIcon from "@mui/icons-material/ArrowBackRounded";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import DeleteOutlineRoundedIcon from "@mui/icons-material/DeleteOutlineRounded";
import PersonAddAlt1RoundedIcon from "@mui/icons-material/PersonAddAlt1Rounded";
import { useNavigate } from "react-router-dom";

import { TYPOGRAPHY } from "../../../theme/typography";
import { organizationPrimaryButtonSx, organizationSecondaryButtonSx } from "../organizationUiSx";

export default function OverviewHeader({
  organization,
  onEdit,
  onInvite,
  onDelete,
}) {
  const navigate = useNavigate();

  return (
    <Box
      sx={{
        minWidth: 0,
        display: "flex",
        justifyContent: "space-between",
        alignItems: "flex-start",
        gap: 2,
        mb: { xs: 2, sm: 3, md: 4 },
        flexDirection: { xs: "column", md: "row" },
      }}
    >
      <Box sx={{ minWidth: 0, flex: 1 }}>
        {/* Back */}

        <Box
          onClick={() => navigate("/organizations")}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            cursor: "pointer",
            color: "#64748B",
            px: 1.25,
            py: 0.7,
            borderRadius: "12px",
            background: "#FFFFFF",
            border: "1px solid #DDE3F1",
            boxShadow: "none",
            transition: "0.2s",

            "&:hover": {
              color: "#2563EB",
            },
          }}
        >
          <ArrowBackRoundedIcon
            sx={{
              fontSize: 18,
            }}
          />

          <Typography sx={TYPOGRAPHY.breadcrumb}>
            Organizations
          </Typography>
        </Box>

        {/* Title */}

        <Typography
          sx={{
            ...TYPOGRAPHY.pageTitle,
            mt: { xs: 1, sm: 1.5 },
            fontSize: { xs: 26, sm: 30, md: 34 },
            lineHeight: { xs: "32px", sm: "38px", md: "42px" },
            overflowWrap: "anywhere",
          }}
        >
          {organization?.name || ""}
        </Typography>

        {/* Description */}

        <Typography
          sx={{
            ...TYPOGRAPHY.pageDescription,
            mt: { xs: 0.75, sm: 1 },
            fontSize: { xs: 13, sm: 15 },
            lineHeight: { xs: 1.5, sm: "24px" },
            maxWidth: 720,
            overflowWrap: "anywhere",
          }}
        >
          {organization?.description || ""}
        </Typography>
      </Box>

      <Box
        sx={{
          display: { xs: "grid", md: "flex" },
          gridTemplateColumns: { xs: "repeat(2, minmax(0, 1fr))", md: "none" },
          alignItems: "center",
          justifyItems: { xs: "stretch", md: "initial" },
          gap: { xs: 1, sm: 1.5, md: 2 },
          width: { xs: "100%", md: "auto" },
          maxWidth: { xs: "100%", sm: 440, md: "none" },
          minWidth: 0,
        }}
      >
        <Button
          variant="contained"
          startIcon={<EditOutlinedIcon />}
          onClick={onEdit}
          sx={{
            width: { xs: "100%", md: "auto" },
            maxWidth: "100%",
            minWidth: 0,
            minHeight: 44,
            height: 48,
            px: { xs: 1, md: 2.8 },
            py: { xs: 0.5, md: 1 },
            justifyContent: "center",
            whiteSpace: { xs: "normal", md: "nowrap" },
            overflowWrap: { xs: "anywhere", sm: "normal" },
            textTransform: "none",

            ...TYPOGRAPHY.formButton,
            fontSize: { xs: 13, sm: 14 },
            lineHeight: { xs: 1.2, sm: "20px" },
            "& .MuiButton-startIcon": { flexShrink: 0, ml: 0, mr: 0.75 },

            color: "#FFFFFF",
            ...organizationPrimaryButtonSx,
            borderRadius: { xs: "12px", md: "14px" },

            "&:hover": {
              background: "linear-gradient(110deg, #7D3CEB 0%, #2F6EEA 100%)",
              boxShadow: "0 7px 15px rgba(83,75,196,.23)",
            },
          }}
        >
          Edit
        </Button>

        <Button
          variant="outlined"
          startIcon={<PersonAddAlt1RoundedIcon />}
          onClick={onInvite}
          aria-label="Invite others to add"
          title="Invite others to add"
          sx={{
            width: { xs: "100%", md: "auto" },
            maxWidth: "100%",
            minWidth: 0,
            minHeight: 44,
            height: 48,
            px: { xs: 1, md: 2.4 },
            py: { xs: 0.5, md: 1 },
            justifyContent: "center",
            whiteSpace: { xs: "normal", md: "nowrap" },
            overflowWrap: { xs: "anywhere", sm: "normal" },
            borderRadius: { xs: "12px", md: "12px" },
            textTransform: "none",
            ...TYPOGRAPHY.formButton,
            fontSize: { xs: 13, sm: 14 },
            lineHeight: { xs: 1.2, sm: "20px" },
            "& .MuiButton-startIcon": { flexShrink: 0, ml: 0, mr: 0.75 },
            color: "#52698B",
            ...organizationSecondaryButtonSx,
            "&:hover": {
              borderColor: "#B9C4D8",
              background: "#F8FAFC",
            },
          }}
        >
          <Box component="span" sx={{ display: { xs: "inline", sm: "none" } }}>
            Invite
          </Box>
          <Box component="span" sx={{ display: { xs: "none", sm: "inline" } }}>
            Invite others to add
          </Box>
        </Button>

        <Button
          variant="contained"
          color="error"
          startIcon={<DeleteOutlineRoundedIcon />}
          onClick={onDelete}
          sx={{
            width: { xs: "auto", md: "auto" },
            maxWidth: "100%",
            minWidth: 0,
            minHeight: 44,
            height: 48,
            px: { xs: 1, md: 2.8 },
            py: { xs: 0.5, md: 1 },
            justifyContent: "center",
            justifySelf: { xs: "end", md: "auto" },
            gridColumn: { xs: 2, md: "auto" },
            whiteSpace: { xs: "normal", md: "nowrap" },
            overflowWrap: { xs: "anywhere", sm: "normal" },
            borderRadius: { xs: "12px", md: "14px" },
            textTransform: "none",

            ...TYPOGRAPHY.formButton,
            fontSize: { xs: 13, sm: 14 },
            lineHeight: { xs: 1.2, sm: "20px" },
            "& .MuiButton-startIcon": { flexShrink: 0, ml: 0, mr: 0.75 },

            background: "#DC3F54",
            boxShadow: "0 4px 10px rgba(220,63,84,.18)",

            "&:hover": {
              background: "#C93248",
              boxShadow: "0 5px 12px rgba(220,63,84,.22)",
            },
          }}
        >
          Delete
        </Button>
      </Box>
    </Box>
  );
}
