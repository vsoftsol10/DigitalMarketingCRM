import { Drawer, Box, Divider, IconButton } from "@mui/material";
import useMediaQuery from "@mui/material/useMediaQuery";
import CloseRoundedIcon from "@mui/icons-material/CloseRounded";

import SidebarHeader from "./SidebarHeader";
import SidebarSection from "./SidebarSection";

import { navigation } from "../../../constants/navigation";

const drawerWidth = 296;

export default function Sidebar({ open = false, onClose = () => {} }) {
  const desktop = useMediaQuery("(min-width:1280px)");

  return (
    <Drawer
      id="primary-navigation"
      variant={desktop ? "permanent" : "temporary"}
      open={desktop || open}
      onClose={onClose}
      ModalProps={{
        keepMounted: true,
      }}
      sx={{
        width: desktop ? drawerWidth : "100%",
        flexShrink: 0,

        "& .MuiDrawer-paper": {
          width: drawerWidth,
          maxWidth: "100vw",
          display: "flex",
          flexDirection: "column",
          boxSizing: "border-box",
          overflow: "hidden",
          top: 0,
          left: 0,
          height: "100%",
          border: "none",
          borderRight: "1px solid #DDE3F1",
          borderRadius: 0,
          background: "rgba(248,250,255,.94)",
          backdropFilter: "blur(22px)",
          boxShadow: "none",
          "@media (max-width: 1279.95px)": {
            width: `min(${drawerWidth}px, 100vw)`,
            height: "100dvh",
            maxHeight: "100dvh",
            pt: "env(safe-area-inset-top)",
            pl: "env(safe-area-inset-left)",
          },
        },
      }}
    >
      <SidebarHeader />

      <IconButton
        aria-label="Close navigation menu"
        onClick={onClose}
        sx={{
          display: "none",
          "@media (max-width: 1279.95px)": {
            display: "inline-flex",
            position: "absolute",
            top: "calc(env(safe-area-inset-top) + 18px)",
            right: 12,
            zIndex: 1,
            width: 44,
            height: 44,
            color: "#52627F",
            border: "1px solid #E1E5F0",
            background: "#FFFFFF",
            "&:hover": { background: "#F8FAFC" },
            "&:focus-visible": { outline: "2px solid rgba(89,116,220,.5)", outlineOffset: 2 },
          },
        }}
      >
        <CloseRoundedIcon />
      </IconButton>

      <Divider sx={{ borderColor: "#DDE3F1" }} />

      <Box
        component="nav"
        aria-label="Main navigation"
        onClick={(event) => {
          if (!desktop && event.target.closest("a")) {
            onClose();
          }
        }}
        sx={{
          flex: 1,
          minHeight: 0,
          overflowY: desktop ? "hidden" : "auto",
          overscrollBehavior: desktop ? "auto" : "contain",
          WebkitOverflowScrolling: desktop ? "auto" : "touch",
          px: 1.75,
          py: 2,
          "@media (max-height: 700px)": {
            py: 0.5,
          },
          "@media (max-height: 600px)": {
            py: 0.25,
          },
          "@media (max-height: 520px)": {
            py: 0,
          },
          "@media (max-width: 1279.95px)": {
            pb: "calc(16px + env(safe-area-inset-bottom))",
          },
        }}
      >
        {navigation.map((section) => (
          <Box key={section.title}>
            {section.title === "SYSTEM" && (
              <Divider
                sx={{
                  my: 1.2,
                  borderColor: "rgba(148, 163, 184, 0.24)",
                  "@media (max-height: 700px)": { my: 0.7 },
                  "@media (max-height: 600px)": { my: 0.4 },
                  "@media (max-height: 520px)": { my: 0.1 },
                }}
              />
            )}
            <SidebarSection
              title={section.title}
              items={section.items}
            />
          </Box>
        ))}
      </Box>

    </Drawer>
  );
}
