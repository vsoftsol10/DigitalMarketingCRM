import { useState } from "react";
import { Outlet } from "react-router-dom";
import { Box } from "@mui/material";

import Sidebar from "../components/layout/sidebar/Sidebar";
import Header from "../components/layout/Header";

export default function DashboardLayout() {
  const [navigationOpen, setNavigationOpen] = useState(false);

  return (
    <Box
      sx={{
        display: "flex",
        minHeight: "100vh",
        bgcolor: "#EDF1FF",
        backgroundImage: "linear-gradient(110deg, #EDF1FF 0%, #F1EDFF 55%, #EFE8FF 100%)",
      }}
    >
      <Sidebar
        open={navigationOpen}
        onClose={() => setNavigationOpen(false)}
      />

      <Box
        sx={{
          flex: 1,
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <Header
          onMenuClick={() => setNavigationOpen(true)}
          navigationOpen={navigationOpen}
        />

        {/* <Box
          component="main"
          sx={{
            flex: 1,
            p: 3,
          }}
        >
          <Outlet />
        </Box> */}
        <Box
          component="main"
          sx={{
            flex: 1,
            minWidth: 0,
            boxSizing: "border-box",
            px: { xs: 2, sm: 3, lg: 5 },
            py: 4,
            overflowY: "auto",
            "@media (max-width: 1279.95px)": {
              width: "100%",
            },
          }}
        >
          <Box
            sx={{
              width: "100%",
              minWidth: 0,
              // maxWidth: "1320px",
              maxWidth: "1180px",
              mx: "auto",
            }}
          >
            <Outlet />
          </Box>
        </Box>
      </Box>
    </Box>
  );
}
