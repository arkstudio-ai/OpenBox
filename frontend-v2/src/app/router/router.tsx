import { lazy } from "react"
import { createBrowserRouter, Navigate } from "react-router"
import { AppErrorBoundary } from "@/app/router/AppErrorBoundary"
import { RequireAuth, RequireAdmin, RedirectIfAuthed } from "@/app/router/guards"
import { routePatterns, paths } from "@/app/router/paths"

const LandingRoute = lazy(() => import("@/routes/landing/LandingRoute"))
const LoginRoute = lazy(() => import("@/routes/auth/LoginRoute"))
const RegisterRoute = lazy(() => import("@/routes/auth/RegisterRoute"))
const GetAppRoute = lazy(() => import("@/routes/get-app/GetAppRoute"))
const SsoCallbackRoute = lazy(() => import("@/routes/auth/SsoCallbackRoute"))
const WorkspaceLayout = lazy(() => import("@/app/layouts/WorkspaceLayout"))
const EmptyChatRoute = lazy(() => import("@/routes/workspace/EmptyChatRoute"))
const AssistantRoute = lazy(() => import("@/routes/workspace/AssistantRoute"))
const ChatRoute = lazy(() => import("@/routes/workspace/ChatRoute"))
const SettingsRoute = lazy(() => import("@/routes/settings/SettingsRoute"))
const BillingRoute = lazy(() => import("@/routes/billing/BillingRoute"))
const ResellerRoute = lazy(() => import("@/routes/reseller/ResellerRoute"))
const CronRoute = lazy(() => import("@/routes/cron/CronRoute"))
const DesktopRoute = lazy(() => import("@/routes/desktop/DesktopRoute"))
const ResourcesRoute = lazy(() => import("@/routes/resources/ResourcesRoute"))
const SkillsRoute = lazy(() => import("@/routes/skills/SkillsRoute"))
const MotionWorkshopRoute = lazy(() => import("@/routes/skills/MotionWorkshopRoute"))
const AuthCenterRoute = lazy(() => import("@/routes/auth-center/AuthCenterRoute"))
const InboxRoute = lazy(() => import("@/routes/inbox/InboxRoute"))
const WikiRoute = lazy(() => import("@/routes/memory/WikiRoute"))
const MemoryRoute = lazy(() => import("@/routes/memory/MemoryRoute"))
const MemoryDebugRoute = lazy(() => import("@/routes/memory/MemoryDebugRoute"))
const TopicRoute = lazy(() => import("@/routes/topics/TopicRoute"))
const NotFoundRoute = lazy(() => import("@/routes/NotFoundRoute"))
const InviteRoute = lazy(() => import("@/routes/invite/InviteRoute"))
const SalesInvitationRoute = lazy(() => import("@/routes/reseller/SalesInvitationRoute"))
const AdminRoute = lazy(() => import("@/routes/admin/AdminRoute"))
const AdminNotificationsRoute = lazy(() => import("@/routes/admin/AdminNotificationsRoute"))
const AdminMessagesRoute = lazy(() => import("@/routes/admin/AdminMessagesRoute"))
const AdminAccountsRoute = lazy(() => import("@/routes/admin/AdminAccountsRoute"))
const AdminFleetRoute = lazy(() => import("@/routes/admin/AdminFleetRoute"))
const AdminSkillsRoute = lazy(() => import("@/routes/admin/AdminSkillsRoute"))
const AdminBillingRoute = lazy(() => import("@/routes/admin/AdminBillingRoute"))
const AdminResellersRoute = lazy(() => import("@/routes/admin/AdminResellersRoute"))
const AdminPricingRoute = lazy(() => import("@/routes/admin/AdminPricingRoute"))
const AdminExamplesRoute = lazy(() => import("@/routes/admin/AdminExamplesRoute"))
const AdminWorkspaceRoute = lazy(() => import("@/routes/admin/AdminWorkspaceRoute"))
const AdminTrajectoriesRoute = lazy(() => import("@/routes/admin/AdminTrajectoriesRoute"))
const AdminTrajectorySessionsRoute = lazy(() => import("@/routes/admin/AdminTrajectorySessionsRoute"))
const AdminTrajectorySessionRoute = lazy(() => import("@/routes/admin/AdminTrajectorySessionRoute"))
const AdminTrajectoryUserRoute = lazy(() => import("@/routes/admin/AdminTrajectoryUserRoute"))
const AdminTrajectoryTurnRoute = lazy(() => import("@/routes/admin/AdminTrajectoryTurnRoute"))
const AdminTrajectoryReplayRoute = lazy(() => import("@/routes/admin/AdminTrajectoryReplayRoute"))

export const router = createBrowserRouter([
  {
    errorElement: <AppErrorBoundary />,
    children: [
      { path: paths.landing, element: <LandingRoute /> },
      {
        path: paths.login,
        element: (
          <RedirectIfAuthed>
            <LoginRoute />
          </RedirectIfAuthed>
        ),
      },
      {
        path: paths.register,
        element: (
          <RedirectIfAuthed>
            <RegisterRoute />
          </RedirectIfAuthed>
        ),
      },
      { path: paths.ssoCallback, element: <SsoCallbackRoute /> },
      { path: paths.getApp, element: <GetAppRoute /> },
      // Public: a shared topic link renders for anyone; the CTA asks to sign in.
      { path: routePatterns.topic, element: <TopicRoute /> },
      {
        path: routePatterns.invite,
        element: (
          <RequireAuth>
            <InviteRoute />
          </RequireAuth>
        ),
      },
      {
        path: routePatterns.resellerInvitation,
        element: (
          <RequireAuth>
            <SalesInvitationRoute />
          </RequireAuth>
        ),
      },
      {
        path: paths.app,
        element: (
          <RequireAuth>
            <WorkspaceLayout />
          </RequireAuth>
        ),
        children: [
          { index: true, element: <EmptyChatRoute /> },
          { path: routePatterns.chat, element: <ChatRoute /> },
          { path: routePatterns.assistant, element: <AssistantRoute /> },
          { path: routePatterns.settings, element: <SettingsRoute /> },
          { path: routePatterns.billing, element: <BillingRoute /> },
          { path: routePatterns.reseller, element: <ResellerRoute /> },
          { path: routePatterns.desktop, element: <DesktopRoute /> },
          { path: routePatterns.cron, element: <CronRoute /> },
          { path: routePatterns.cronJob, element: <CronRoute /> },
          { path: routePatterns.resources, element: <ResourcesRoute /> },
          { path: routePatterns.skills, element: <SkillsRoute /> },
          { path: routePatterns.mediaWorkshop, element: <MotionWorkshopRoute /> },
          { path: routePatterns.authCenter, element: <AuthCenterRoute /> },
          { path: routePatterns.inbox, element: <InboxRoute /> },
          { path: routePatterns.memory, element: <MemoryRoute /> },
          { path: routePatterns.wiki, element: <WikiRoute /> },
          { path: routePatterns.memoryDebug, element: <MemoryDebugRoute /> },
          {
            // The console shell sits behind one role check; every column below
            // it is a plain child, so `RequireAdmin` runs exactly once (§4.2).
            path: routePatterns.admin,
            element: (
              <RequireAdmin>
                <AdminRoute />
              </RequireAdmin>
            ),
            children: [
              { index: true, element: <Navigate to={paths.adminFleet} replace /> },
              { path: routePatterns.adminFleet, element: <AdminFleetRoute /> },
              { path: routePatterns.adminAccounts, element: <AdminAccountsRoute /> },
              { path: routePatterns.adminNotifications, element: <AdminNotificationsRoute /> },
              { path: routePatterns.adminMessages, element: <AdminMessagesRoute /> },
              { path: routePatterns.adminSkills, element: <AdminSkillsRoute /> },
              // React Router ranks branches by score before matching, and
              // `billing/workspaces/:workspaceId` scores higher than
              // `billing/:tab?` (two static segments beat one dynamic), so the
              // detail route wins whatever the array order. Listed first anyway
              // so the file reads the way it resolves.
              { path: routePatterns.adminWorkspace, element: <AdminWorkspaceRoute /> },
              { path: routePatterns.adminBilling, element: <AdminBillingRoute /> },
              { path: routePatterns.adminResellers, element: <AdminResellersRoute /> },
              { path: routePatterns.adminPricing, element: <AdminPricingRoute /> },
              { path: routePatterns.adminExamples, element: <AdminExamplesRoute /> },
              { path: routePatterns.adminTrajectories, element: <AdminTrajectoriesRoute /> },
              { path: routePatterns.adminTrajectorySessions, element: <AdminTrajectorySessionsRoute /> },
              { path: routePatterns.adminTrajectorySession, element: <AdminTrajectorySessionRoute /> },
              { path: routePatterns.adminTrajectoryUser, element: <AdminTrajectoryUserRoute /> },
              { path: routePatterns.adminTrajectoryTurn, element: <AdminTrajectoryTurnRoute /> },
              { path: routePatterns.adminTrajectoryReplay, element: <AdminTrajectoryReplayRoute /> },
            ],
          },
        ],
      },
      { path: "*", element: <NotFoundRoute /> },
    ],
  },
])
