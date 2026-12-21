# Independent recreation. Run Rscript analysis.R from the package root.
# Scoring decisions and limits of the moderator calculation are in README.md.
raw <- read.csv2("inputs/gl2003-replication-raw-2023-03-28.csv", fileEncoding="latin1",
                 na.strings=c("", "-9"))
# The targets each step of the analysis plan produces. They are listed here because
# the app hides analysis_plan.json, like every file near the expected values, from a run.
steps <- lapply(list(
  A01=28:29, A02=58:59, A03=c(74:76, 81:97), A04=99:110,
  A05=115:116, A06=117:118, A07=c(119, 130:132)
), function(index) sprintf("T%03d", index))
target <- unlist(steps, use.names=FALSE)
est <- setNames(rep(NA_real_, length(target)), target)
put <- function(index, values) {
  key <- sprintf("T%03d", index)
  stopifnot(length(values)==length(index), key %in% target, is.na(est[key]))
  est[key] <<- as.numeric(values)
}
items <- function(prefix, size, maximum) {
  x <- raw[startsWith(names(raw), prefix)]
  stopifnot(ncol(x)==size, all(is.na(x) | (x>=1 & x<=maximum)))
  x
}
nfc <- items("NC01_", 16, 7)
affect <- items("BK01_", 3, 9)
check <- items("IK01_", 4, 2)
stopifnot(all(rowSums(check==2)==raw$IK01, na.rm=TRUE))
d <- data.frame(
  condition=factor(raw$RD01, levels=c(2,3,1), labels=c("negative","none","positive")),
  cognition=rowMeans(nfc, na.rm=TRUE), affect=rowMeans(affect, na.rm=TRUE),
  remembered=raw$BK03_07,
  correct=rowSums(sweep(as.matrix(check), 2, c(1,2,1,2), "=="))==4
)
eligible <- complete.cases(d[c("condition","cognition","affect")])
stopifnot(all(raw$IN02[eligible]==1))
# Verify that NFC items are positively keyed in both versions of the survey.
for (version in unique(raw$QUESTNNR[eligible])) {
  x <- nfc[eligible & raw$QUESTNNR==version, ]
  item_rest <- sapply(seq_along(x), function(j) {
    cor(x[[j]], rowMeans(x[-j],na.rm=TRUE), use="complete.obs")
  })
  stopifnot(all(item_rest>0))
}
d <- d[eligible,]
n <- nrow(d)
put(28,n)
# Cohen f, three conditions, alpha = .05, balanced design.
k <- nlevels(d$condition)
put(29,100*pf(qf(.95,k-1,n-k),k-1,n-k,ncp=n*.2^2,lower.tail=FALSE))
model_stats <- function(m) {
  s <- summary(m)
  f <- unname(s$fstatistic)
  c(f[1],pf(f[1],f[2],f[3],lower.tail=FALSE),s$r.squared)
}
put(58:59,model_stats(lm(remembered~condition,d))[1:2])
main <- lm(affect~condition*cognition,d)
put(74:76,model_stats(main))
put(81:82,c(sigma(main),summary(main)$adj.r.squared))
a <- anova(main)
es <- as.data.frame(effectsize::eta_squared(a,partial=FALSE,ci=.90,alternative="two.sided"))
stopifnot(all(es$Parameter==rownames(a)[1:3]))
for (i in 1:3) {
  put(83:87+5*(i-1),c(a[i,"F value"],a[i,"Pr(>F)"],es$Eta2[i],es$CI_low[i],es$CI_high[i]))
}
groups <- c("positive","negative","none")
for (i in seq_along(groups)) {
  m <- lm(affect~cognition, d[d$condition==groups[i],])
  put(99:102+4*(i-1), coef(summary(m))["cognition",])
}
# Compare the two focal tests (Table 3) using Table 4's Fisher transformation.
# Only the earlier study's F, test df and sample size come from the paper.
partial_eta <- function(F, num, den) F*num/(F*num+den)
orig <- partial_eta(6.40,1,154)
replication <- partial_eta(a[3,"F value"],a[3,"Df"],df.residual(main))
z <- atanh(sqrt(c(orig,replication)))
Q <- diff(z)^2 / sum(1/(c(160,n)-3))
put(115:116,c(Q,pchisq(Q,1,lower.tail=FALSE)))
put(117:118,model_stats(lm(affect~condition,d))[1:2])
restricted <- subset(d,correct)
put(119,nrow(restricted))
put(130:132,model_stats(update(main,data=restricted)))
stopifnot(length(est)==44,all(is.finite(est)))
# Keep unrounded estimates and their analysis step together.
results <- list()
for (step in names(steps)) {
  for (id in steps[[step]]) {
    row <- list(id=id, step=step, value=est[[id]])
    if (id == "T029") row$unit <- "%"
    results[[length(results)+1]] <- row
  }
}
dir.create("outputs", showWarnings=FALSE)
jsonlite::write_json(list(results=results), "outputs/results.json",
                     digits=NA, pretty=TRUE, auto_unbox=TRUE)
