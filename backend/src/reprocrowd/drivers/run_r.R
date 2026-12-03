local({
  fields <- c("RC_R_SCRIPT", "RC_R_NONCE", "RC_R_SENTINEL")
  args <- Sys.getenv(fields, unset = NA_character_)
  if (all(is.na(args))) args <- setNames(commandArgs(trailingOnly = TRUE), fields)
  stopifnot(!anyNA(args))
  Sys.unsetenv(fields)
  sys.source(args[["RC_R_SCRIPT"]], envir = new.env(parent = globalenv()))
  base::writeLines(args[["RC_R_NONCE"]], args[["RC_R_SENTINEL"]], useBytes = TRUE)
})
