from firebase import firebase
from firebase.firebase import FirebaseApplication
firebaseConfig = {
  "apiKey": "AIzaSyB8OWTajR88igBJUwNO0fF-Gq-yqU3Q5xo",
  "authDomain": "invoice-generator-4efa3.firebaseapp.com",
  "databaseURL": "https://invoice-generator-4efa3-default-rtdb.asia-southeast1.firebasedatabase.app",
  "projectId": "invoice-generator-4efa3",
  "storageBucket": "invoice-generator-4efa3.firebasestorage.app",
  "messagingSenderId": "1020791219651",
  "appId": "1:1020791219651:web:83a80cca56dd88a458c976",
  "measurementId": "G-EWHJCZJFZ5",
  "databaseURL" : "https://invoice-generator-4efa3-default-rtdb.asia-southeast1.firebasedatabase.app/"
};
firebase1 = FirebaseApplication(firebaseConfig["databaseURL"],None)
result = firebase1.post("/invoices",{"foo":"bar"})
print(result)