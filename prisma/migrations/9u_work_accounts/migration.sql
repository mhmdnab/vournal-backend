-- vournal work sign-in (design 2026-12-12): where an account was made and when it first used the
-- app or vournal life, which sign-in each refresh token belongs to, and an ordered feed of account
-- events for the work service. Additive only.
-- AlterTable
ALTER TABLE "User" ADD COLUMN "signupSource" TEXT NOT NULL DEFAULT 'app',
ADD COLUMN "personalUsedAt" TIMESTAMP(3);

-- AlterTable
ALTER TABLE "RefreshToken" ADD COLUMN "audience" TEXT NOT NULL DEFAULT 'personal';

-- CreateTable
CREATE TABLE "AccountEvent" (
    "id" SERIAL NOT NULL,
    "kind" TEXT NOT NULL,
    "userId" TEXT NOT NULL,
    "otherUserId" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "AccountEvent_pkey" PRIMARY KEY ("id")
);
