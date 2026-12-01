#!/bin/bash
date
pwd
sleep 2
echo -e "\nChecking the environment \n"
echo $DIRACSITE
ghostname=`hostname --long 2>&1`
gipname=`hostname --ip-address 2>&1`
echo $ghostname "has address" $gipname
uname -a
cat /etc/redhat-release
env | sort

# make a summary later
TESTDOWNLOAD="Failed: Please check log for errors."
TESTUPLOAD="Failed: Please check log for errors."
TESTREMOVE="Failed: Please check log for errors."
TESTLISTLFN="Failed: Please check log for errors."

echo -e " \n ================================== \n"

# **** who am i ***
dirac-proxy-info

echo -e " \n"

# use some CPU to prevent job getting killed for sitting idle
perl -e '$z=time()+(2*60); while (time()<$z) { $j++; $j *= 1.1 for (1..9999); }'

echo -e "\n"
echo -e "Any dirac stuff available (dirac-version, dirac-admin-get-site-mask) ?"
dirac-version
dirac-admin-get-site-mask

echo -e "\n"
echo -e "Downloading testfile (/comet.j-parc.jp/user/dirac01.test/dirac01.testfile.txt)"
dirac-dms-get-file /comet.j-parc.jp/user/dirac01.test/dirac01.testfile.txt
cksum dirac01.testfile.txt
# ideally this should be automated with some exit code (maybe later...)
echo -e "Expected: 2195482023 36 dirac01.testfile.txt \n"
TESTCHKSUM=`cksum dirac01.testfile.txt | awk {'print $1'}`
if [ ! -z ${TESTCHKSUM} ]; then
    if [ $TESTCHKSUM == 2195482023 ]; then
        TESTDOWNLOAD="Success"
    else
        echo "Unexpected checksum found: ${TESTCHKSUM}"
    fi
fi

echo -e "Creating a file, uploading it to gfe02"
MYDATE=`date +%s`
# for running within a UI
if [ -z "${DIRACSITE}" ]; then
  DIRACSITE=`hostname`
fi
env > testfile.${MYDATE}.${DIRACSITE}.txt
echo "File to be uploaded: " testfile.${MYDATE}.${DIRACSITE}.txt
dirac-dms-add-file -ddd /comet.j-parc.jp/user/d/daniela.bauer/testfile.${MYDATE}.${DIRACSITE}.txt testfile.${MYDATE}.${DIRACSITE}.txt UKI-LT2-IC-HEP-disk 2>&1 | tee dmsaddlog.${MYDATE}.txt
# prepare summary
if [ $? == 0 ];then
    ISITGOOD=`grep "Successfully uploaded file to" dmsaddlog.${MYDATE}.txt | wc -l`
    echo $ISITGOOD
    if [ $ISITGOOD == 1 ];then
        TESTUPLOAD="Success"
    fi
fi

sleep 3
echo -e "\n"
echo "Testing dirac-dms-lfn-replicas command"
dirac-dms-lfn-replicas -ddd /comet.j-parc.jp/user/d/daniela.bauer/testfile.${MYDATE}.${DIRACSITE}.txt 2>&1 | tee dmslfnrep.${MYDATE}.txt

if [ $? == 0 ];then
    ISITGOOD=`grep "'Failed': {}}}" dmslfnrep.${MYDATE}.txt | wc -l`
    if [ $ISITGOOD == 1 ];then
        TESTLISTLFN="Success"
    fi
fi

sleep 3
echo -e "\n"
echo "Removing file"
dirac-dms-remove-files /comet.j-parc.jp/user/d/daniela.bauer/testfile.${MYDATE}.${DIRACSITE}.txt 2>&1 | tee dmsremove.${MYDATE}.txt
if [ $? == 0 ];then
    ISITGOOD=`grep "Successfully removed" dmsremove.${MYDATE}.txt | wc -l`
    if [ $ISITGOOD == 1 ];then
        TESTREMOVE="Success"
    fi
fi

sleep 3

echo -e "\nSummary:\n"
echo "All Arguments: $@"
echo "Arguments (testarg1, testarg2): $1, $2"
echo ${DIRACSITE}
if [ "${DIRACSITE}" == "LCG.UKI-LT2-IC-HEP.uk" ] || [ "${DIRACSITE}" == "LCG.UKI-SOUTHGRID-RALPP.uk" ];then
     echo "Checking number of threads: NSLOTS=${NSLOTS}"
     echo "Checking number of threads: OMP_NUM_THREADS=${OMP_NUM_THREADS}"
fi
echo "File download: ${TESTDOWNLOAD}"
echo "File upload: ${TESTUPLOAD}"
echo "List LFN: ${TESTLISTLFN}"
echo "File remove: ${TESTREMOVE}"

echo -e "\nI am done here."

