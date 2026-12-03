args <- commandArgs(trailingOnly = TRUE)
stopifnot(length(args) == 3L)
local({
  sys.source(args[[1L]], envir = new.env(parent = globalenv()))
  base::writeLines(args[[2L]], args[[3L]], useBytes = TRUE)
})
