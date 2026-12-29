local({
  fields <- c("RC_R_SCRIPT", "RC_R_OUTPUT", "RC_R_NONCE", "RC_R_SENTINEL", "RC_R_WORK")
  args <- Sys.getenv(fields, unset = NA_character_)
  if (all(is.na(args))) {
    legacy <- commandArgs(trailingOnly = TRUE)
    if (length(legacy) == 4L) legacy <- c(legacy, getwd())
    args <- setNames(legacy, fields)
  }
  stopifnot(!anyNA(args))
  Sys.unsetenv(fields)
  error_count <- 0L
  abort_chunk <- function(text, options) {
    error_count <<- error_count + 1L
    stop(text, call. = FALSE)
  }
  evaluate_chunk <- function(input, ..., stop_on_error = 2L) {
    # knitr normally chooses stop_on_error from the authors' chunk options.
    withCallingHandlers(
      evaluate::evaluate(input, ..., stop_on_error = 2L),
      error = function(error) error_count <<- error_count + 1L
    )
  }
  install_hooks <- function(input) {
    knitr::opts_chunk$set(error = FALSE)
    knitr::knit_hooks$set(error = abort_chunk, evaluate = evaluate_chunk)
  }
  # Output formats can set their own hooks. Install ours again just before knitting.
  install_hooks(args[["RC_R_SCRIPT"]])
  setHook("rmarkdown.onKnit", install_hooks, action = "append")
  rmarkdown::render(
    args[["RC_R_SCRIPT"]], output_dir = args[["RC_R_OUTPUT"]], quiet = FALSE,
    knit_root_dir = args[["RC_R_WORK"]],
    envir = new.env(parent = globalenv())
  )
  if (error_count != 0L) base::stop("R Markdown contained a chunk error.", call. = FALSE)
  tmp <- base::tempfile("rc-sentinel-", tmpdir = base::dirname(args[["RC_R_SENTINEL"]]))
  base::writeLines(args[["RC_R_NONCE"]], tmp, useBytes = TRUE)
  if (!base::file.rename(tmp, args[["RC_R_SENTINEL"]])) base::stop("Could not write sentinel.", call. = FALSE)
})
